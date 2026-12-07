# Errors

Errors are raised as the DB-API exceptions psycopg raises, with the SQLSTATE in `.sqlstate` and PostgreSQL's
message: `err.sqlstate == "23505"`.

| SQLSTATE | Exception | When |
|---|---|---|
| 23505 | `UniqueViolation` (an `IntegrityError`) | duplicate key |
| 23503 | `ForeignKeyViolation` (an `IntegrityError`) | a foreign key refuses the change |
| 23502 | `NotNullViolation` (an `IntegrityError`) | NULL into a NOT NULL column |
| 22P02, 22003, 22001 | `DataError` | bad input syntax, number out of range, value too long |
| 22023 | `InvalidParameterValue` | a setting's value is refused; a JSON function got the wrong kind of value |
| 42P01, 42703 | `UndefinedTable`, `UndefinedColumn` | unknown table or column |
| 42704 | `UndefinedObject` | unknown setting (`SHOW`, `SET`, `current_setting`) |
| 42601 | `SyntaxError` | SQL syntax error |
| 55P02 | `CantChangeRuntimeParam` | a setting only the server configuration may change |
| 25P02 | `InFailedSqlTransaction` | any statement after an error, until ROLLBACK |
| 0A000 | `NotSimulated` | valid PostgreSQL that is not simulated: see [limits](limits.md) |

After an error the transaction is aborted, as on PostgreSQL: roll back (or roll back to a savepoint) before the
next statement.
