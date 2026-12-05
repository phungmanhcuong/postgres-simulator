# Limits

This is PostgreSQL's behaviour reproduced on SQLite for the SQL that application code sends. It is not PostgreSQL.

## Not simulated

Raises `NotSimulated` or a syntax error: `LATERAL`, array columns (`INT[]`; `array_agg` and `ARRAY[...]` values work),
`ENUM` and other user-defined types, computed columns (`GENERATED ALWAYS AS (expr)`), writing through a view,
`generate_series` over dates, triggers, functions and procedures, extensions, `COPY`, schemas other than the default,
system catalogs (`pg_catalog`) and `information_schema` beyond `tables`, `columns` and `views`, `SET` / `SHOW`,
`EXPLAIN`, full-text search, `CHAR(n)`, `NaN` / `Infinity`, composite foreign keys with `MATCH FULL` or
`SET NULL (column)`, `UNIQUE NULLS NOT DISTINCT`, row tests such as `(a, b) IS NULL`.

## Simulated with a difference

| Topic | Difference |
|---|---|
| Concurrency | One connection is one database. No locks, no isolation levels; `FOR UPDATE` is accepted and does nothing |
| `numeric` arithmetic | Computed in 64-bit floats, rounded and formatted at PostgreSQL's scale: right to 15 significant digits, so money-sized sums and rounding agree, 20-digit arithmetic does not. A `NUMERIC` column declared without precision shows a value with the digits it has (`2.5`, where PostgreSQL remembers `2.5000` if that was written) |
| Time zones | The session's time zone is UTC. `TIMESTAMPTZ` input with an offset is converted; `AT TIME ZONE` works with IANA names; `SET TIME ZONE` is refused |
| Identifiers | Names without quotes fold to lower case. Quoted names keep their case, but two names that differ only by case cannot exist in one table, and a quoted name is found without quotes too |
| Text comparison | Columns and literals sort and compare like PostgreSQL's default `en_US` locale approximately |
| Type checking | The mismatches that application code meets are refused (`text + integer`, `boolean = integer`, `CASE` / `COALESCE` / `UNION` of text and number, `WHERE` on a number, an integer for a boolean column). A wrong argument type for a function is not always caught |
| Data-modifying `WITH` | Every part reads the rows as they were before the statement, as in PostgreSQL. The writers run twice inside (once to learn what they return); a function with side effects other than a sequence would be seen twice |
| Rows with equal sort keys | PostgreSQL's order among them is not defined; here it is the engine's. Give `ORDER BY` a tie-breaker |
| `UPDATE ... FROM` with several matches | PostgreSQL takes one of the matching rows; here the first |
| Order of constraint checks | When a row breaks two constraints, the error reported can be the other one |
| Error messages | SQLSTATE codes follow the recordings; messages are PostgreSQL's for the common cases and shorter elsewhere |
| JSON | `jsonb` values, operators and the functions in the [reference](reference.md#json); JSON path queries (`@?`, `jsonb_path_query`) and set-returning functions (`jsonb_array_elements`, `jsonb_each`) are not simulated |
| Performance | meant for unit tests, not for load |

HELDOUT
