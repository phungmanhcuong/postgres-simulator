"""DB-API exceptions with PostgreSQL's SQLSTATE codes, named as psycopg names them."""


class Error(Exception):
    sqlstate = None

    def __new__(cls, message: str = "", sqlstate: str = None, *args, **kwargs):
        if cls is Error and sqlstate in BY_CODE:        # Error(msg, "23505") is a UniqueViolation, as in psycopg
            cls = BY_CODE[sqlstate]
        return super().__new__(cls, message)

    def __init__(self, message: str = "", sqlstate: str = None):
        super().__init__(message)
        if sqlstate:
            self.sqlstate = sqlstate

    @property
    def pgcode(self):
        return self.sqlstate


class InterfaceError(Error):
    pass


class DatabaseError(Error):
    pass


class DataError(DatabaseError):
    pass


class OperationalError(DatabaseError):
    pass


class IntegrityError(DatabaseError):
    pass


class InternalError(DatabaseError):
    pass


class ProgrammingError(DatabaseError):
    pass


class NotSupportedError(DatabaseError):
    pass


class NotSimulated(NotSupportedError):
    """The statement uses something this simulator does not cover (see docs/limits.md)."""
    sqlstate = "0A000"


def _make(name: str, base: type, code: str) -> type:
    return type(name, (base,), {"sqlstate": code})


UniqueViolation = _make("UniqueViolation", IntegrityError, "23505")
NotNullViolation = _make("NotNullViolation", IntegrityError, "23502")
ForeignKeyViolation = _make("ForeignKeyViolation", IntegrityError, "23503")
CheckViolation = _make("CheckViolation", IntegrityError, "23514")
StringDataRightTruncation = _make("StringDataRightTruncation", DataError, "22001")
InvalidTextRepresentation = _make("InvalidTextRepresentation", DataError, "22P02")
NumericValueOutOfRange = _make("NumericValueOutOfRange", DataError, "22003")
DivisionByZero = _make("DivisionByZero", DataError, "22012")
DatetimeFieldOverflow = _make("DatetimeFieldOverflow", DataError, "22008")
InvalidDatetimeFormat = _make("InvalidDatetimeFormat", DataError, "22007")
UndefinedTable = _make("UndefinedTable", ProgrammingError, "42P01")
UndefinedColumn = _make("UndefinedColumn", ProgrammingError, "42703")
UndefinedFunction = _make("UndefinedFunction", ProgrammingError, "42883")
DuplicateTable = _make("DuplicateTable", ProgrammingError, "42P07")
DuplicateColumn = _make("DuplicateColumn", ProgrammingError, "42701")
SyntaxError = _make("SyntaxError", ProgrammingError, "42601")  # noqa: A001  (psycopg's name)
AmbiguousColumn = _make("AmbiguousColumn", ProgrammingError, "42702")
GroupingError = _make("GroupingError", ProgrammingError, "42803")
DatatypeMismatch = _make("DatatypeMismatch", ProgrammingError, "42804")
InFailedSqlTransaction = _make("InFailedSqlTransaction", InternalError, "25P02")
FeatureNotSupported = _make("FeatureNotSupported", NotSupportedError, "0A000")
InvalidParameterValue = _make("InvalidParameterValue", DataError, "22023")
UndefinedObject = _make("UndefinedObject", ProgrammingError, "42704")
CantChangeRuntimeParam = _make("CantChangeRuntimeParam", OperationalError, "55P02")
ObjectNotInPrerequisiteState = _make("ObjectNotInPrerequisiteState", OperationalError, "55000")
InvalidForeignKey = _make("InvalidForeignKey", ProgrammingError, "42830")

# the class psycopg raises for each SQLSTATE these classes cover
BY_CODE = {c.sqlstate: c for c in list(globals().values())
           if isinstance(c, type) and issubclass(c, Error) and c.__dict__.get("sqlstate") and c is not NotSimulated}
