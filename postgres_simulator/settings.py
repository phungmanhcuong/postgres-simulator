"""SET, SET LOCAL, RESET, SHOW, current_setting() and set_config() of PostgreSQL's own settings, checked against
pg_settings of 15, 16 and 17 and recorded answers (features_0_5.json): values are checked by type, unit, range and
context as the server checks them, and SHOW prints them as the server does (5000 ms is "5s", 2048 kB is "2MB").

A plain SET made in a transaction that rolls back is undone; SET LOCAL lasts until the transaction ends."""
from __future__ import annotations

import re

from . import errors
from .settings_data import catalog

TIME = [("us", 0.001), ("ms", 1), ("s", 1000), ("min", 60000), ("h", 3600000), ("d", 86400000)]
MEMORY = [("B", 1 / 1024), ("kB", 1), ("MB", 1024), ("GB", 1024 ** 2), ("TB", 1024 ** 3)]
BASE = {"ms": ("time", 1), "s": ("time", 1000), "min": ("time", 60000), "B": ("memory", 1 / 1024), "kB": ("memory", 1),
        "8kB": ("memory", 8), "MB": ("memory", 1024)}
TRUE = ("on", "true", "yes", "1")
FALSE = ("off", "false", "no", "0")
LISTS = {"search_path", "temp_tablespaces", "session_preload_libraries", "local_preload_libraries",
         "shared_preload_libraries", "debug_io_direct"}
STYLES = {"iso": "ISO", "sql": "SQL", "postgres": "Postgres", "german": "German"}
ORDERS = {"dmy": "DMY", "euro": "DMY", "european": "DMY", "mdy": "MDY", "us": "MDY", "noneuro": "MDY",
          "noneuropean": "MDY", "ymd": "YMD"}


def bad(message: str, code: str = "22023") -> errors.Error:
    return errors.Error(message, code)


class Settings:
    def __init__(self, version: int):
        self.version = version
        self.catalog = catalog(version)
        self.names = {k.lower(): k for k in self.catalog}
        self.values = {k: row[0] for k, row in self.catalog.items()}
        self.custom: dict = {}             # dotted names (my.flag) set by the session
        self.saved = None                  # values when the transaction began, for ROLLBACK
        self.in_transaction = lambda: True # the engine tells whether a transaction is open
        self.local = None                  # values before the first SET LOCAL, for the end of the transaction

    # ------------------------------------------------------------------------------------------- transactions
    def _remember(self):
        if self.saved is None and self.in_transaction():
            self.saved = (dict(self.values), dict(self.custom))

    def end(self, committed: bool):
        """The transaction ends: SET LOCAL values go back; on ROLLBACK every SET of the transaction goes back."""
        if not committed and self.saved is not None:
            self.values, self.custom = dict(self.saved[0]), dict(self.saved[1])
        elif self.local is not None:
            self.values.update(self.local[0])
            for name, value in self.local[1].items():
                if value is None:
                    self.custom.pop(name, None)
                else:
                    self.custom[name] = value
        self.saved = self.local = None

    # ------------------------------------------------------------------------------------------------ lookups
    def canonical(self, name: str, missing_ok: bool = False):
        found = self.names.get(name.lower())
        if found is None and not missing_ok:
            raise bad(f'unrecognized configuration parameter "{name}"', "42704")
        return found

    def show(self, name: str) -> tuple:
        """(column, value) of SHOW name."""
        if "." in name:
            if name.lower() not in self.custom:
                raise bad(f'unrecognized configuration parameter "{name}"', "42704")
            return name.lower(), self.custom[name.lower()]
        real = self.canonical(name)
        return real, self.values[real]

    def current(self, name: str, missing_ok: bool = False):
        if name is None:
            return None
        if "." in name:
            if name.lower() in self.custom:
                return self.custom[name.lower()]
            if missing_ok:
                return None
            raise bad(f'unrecognized configuration parameter "{name}"', "42704")
        real = self.canonical(name, missing_ok)
        return None if real is None else self.values[real]

    # ------------------------------------------------------------------------------------------------ changes
    def set(self, name: str, raw, local: bool = False, in_transaction: bool = True) -> str:
        """SET name = raw (raw: the text after = or TO; None for DEFAULT). Returns the value SHOW will print."""
        if "." in name:
            self._remember()
            key = name.lower()
            if local and in_transaction:
                if self.local is None:
                    self.local = ({}, {})
                self.local[1].setdefault(key, self.custom.get(key))
            self.custom[key] = "" if raw is None else self._text(raw)
            return self.custom[key]
        real = self.canonical(name)
        shown, kind, unit, low, high, choices, context = self.catalog[real]
        if context == "internal":
            raise bad(f'parameter "{real.lower()}" cannot be changed', "55P02")
        if context == "postmaster":
            raise bad(f'parameter "{real.lower()}" cannot be changed without restarting the server', "55P02")
        if context == "sighup":
            raise bad(f'parameter "{real.lower()}" cannot be changed now', "55P02")
        if context in ("backend", "superuser-backend"):
            raise bad(f'parameter "{real.lower()}" cannot be set after connection start', "55P02")
        value = shown if raw is None else self._value(real, raw, kind, unit, low, high, choices)
        if raw is None:
            value = self.catalog[real][0]
        if not in_transaction:
            local = False                    # SET LOCAL outside a transaction does nothing lasting (a warning)
            if raw is not None and local:
                return self.values[real]
        self._remember()
        if local:
            if self.local is None:
                self.local = ({}, {})
            self.local[0].setdefault(real, self.values[real])
        elif self.local is not None:                  # a session SET after SET LOCAL wins at commit (recorded)
            self.local[0].pop(real, None)
        self.values[real] = value
        return value

    def reset_all(self):
        self._remember()
        for real, row in self.catalog.items():
            if row[6] in ("user", "superuser"):
                self.values[real] = row[0]
        self.custom.clear()

    # ------------------------------------------------------------------------------------------------ parsing
    @staticmethod
    def _items(raw: str) -> list:
        """The comma-separated items of a SET value: ('quoted', text) for 'x', ('ident', text) for "x" or x."""
        out = []
        for m in re.finditer(r"\s*('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|[^,\s]+(?:\s+[^,\s]+)*)\s*(?:,|$)", raw.strip()):
            item = m.group(1)
            if item.startswith("'"):
                out.append(("quoted", item[1:-1].replace("''", "'")))
            elif item.startswith('"'):
                out.append(("ident", item))
            else:
                out.append(("word", item))
        return out

    def _text(self, raw: str) -> str:
        items = self._items(raw)
        return ", ".join(t if k != "word" else t.lower() for k, t in items)

    def _value(self, real, raw, kind, unit, low, high, choices) -> str:
        items = self._items(raw)
        if real.lower() in LISTS:
            return ", ".join(t if k == "ident" else t if k == "quoted" else t.lower() for k, t in items)
        if real == "DateStyle":
            return self._datestyle(" ".join(t for _, t in items))
        if len(items) != 1:
            raise bad(f'SET {real.lower()} takes only one argument')
        text = items[0][1]
        if kind == "bool":
            word = text.strip().lower()
            if word and (any(w.startswith(word) for w in ("true", "yes")) or word in ("on", "1")):
                return "on"                           # PostgreSQL takes any prefix of true/yes/false/no (recorded)
            if word and (any(w.startswith(word) for w in ("false", "no")) or word in ("of", "off", "0")):
                return "off"
            raise bad(f'parameter "{real}" requires a Boolean value')
        if kind == "enum":
            for choice in choices or ():
                if choice.lower() == text.strip().lower():
                    return choice
            raise bad(f'invalid value for parameter "{real}": "{text}"')
        if kind in ("integer", "real"):
            return self._number(real, text, kind, unit, low, high)
        if real == "TimeZone":
            return self._zone(text)
        return text

    def _number(self, real, text, kind, unit, low, high) -> str:
        m = re.fullmatch(r"\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z]*)\s*", text)
        if not m:
            raise bad(f'invalid value for parameter "{real}": "{text}"')
        number, given = float(m.group(1)), m.group(2)
        family, scale = BASE.get(unit or "", (None, 1))
        if given:
            table = dict(TIME if family == "time" else MEMORY if family == "memory" else [])
            if given not in table:
                raise bad(f'invalid value for parameter "{real}": "{text}"')
            number = number * table[given] / scale
        if kind == "integer":
            if given == "" and "." in m.group(1) or "e" in m.group(1).lower() and given == "":
                number = round(number)
            number = int(round(number))
        lo, hi = float(low), float(high)
        if not lo <= number <= hi:
            shown = f"{number:g}" if kind == "real" else str(number)
            if unit:
                shown += f" {unit}"
            if self.version >= 17 and unit:
                span = f"{low} {unit} .. {high} {unit}"
            else:
                span = f"{low} .. {high}"
            raise bad(f'{shown} is outside the valid range for parameter "{real}" ({span})')
        if kind == "real":
            return f"{number:g}"
        return self._units(int(number), unit)

    @staticmethod
    def _units(value: int, unit) -> str:
        """An integer setting as SHOW prints it: in the largest unit that divides it exactly."""
        if not unit or value in (0, -1):
            return str(value)
        family, scale = BASE.get(unit, (None, 1))
        if family is None:
            return f"{value}{unit}"
        table = TIME if family == "time" else MEMORY
        amount = value * scale
        best = None
        for name, size in table:
            if size < scale or (family == "memory" and name == "B"):
                continue
            if amount % size == 0:
                best = (name, amount // size)
        if best is None:
            return f"{value}{unit}"
        return f"{int(best[1])}{best[0]}"

    def _datestyle(self, text: str) -> str:
        style, order = self.values["DateStyle"].split(", ")
        for word in re.split(r"[\s,]+", text.strip()):
            if not word:
                continue
            if word.lower() in STYLES:
                style = STYLES[word.lower()]
            elif word.lower() in ORDERS:
                order = ORDERS[word.lower()]
            else:
                raise bad(f'invalid value for parameter "DateStyle": "{text}"')
        return f"{style}, {order}"

    @staticmethod
    def _zone(text: str) -> str:
        if re.fullmatch(r"[+-]?\d{1,2}(:\d{2})?", text.strip()) or text.upper() in ("UTC", "GMT", "Z"):
            return text
        try:
            import zoneinfo
            zoneinfo.ZoneInfo(text)
            return text
        except Exception:  # noqa: BLE001
            raise bad(f'invalid value for parameter "TimeZone": "{text}"') from None
