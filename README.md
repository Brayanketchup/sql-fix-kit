# sql-fix-kit

[![tests](https://github.com/Brayanketchup/sql-fix-kit/actions/workflows/tests.yml/badge.svg)](https://github.com/Brayanketchup/sql-fix-kit/actions/workflows/tests.yml)

**Write data-fix SQL that is safe to run by hand.** `sqlfix` reads the live rows, then writes a SQL file where every statement changes one row, only if that row still holds the values you saw. You get a check to run first, a check to run after, a backup and an undo. The tool itself **never writes to the database**.

I built the first version at work, for one-off MySQL fixes on old MyISAM tables, where there is no rollback and a wrong `UPDATE` is final. This is the generic public version.

```sql
-- ===== 0. PRE-CHECK (read-only)
-- expect: 2 | 0
SELECT COUNT(*) AS rows_found, ... ;

-- ===== 1. users: 2 statements, each must say 1 row affected
UPDATE `users` SET `locked`=0, `updated_at`=NOW() WHERE `id`=101 AND `locked`=1 AND ... LIMIT 1;  -- name=Ana

-- ===== V. VERIFY (read-only), after the last section
-- ===== U. UNDO (only if the change has to be reversed). Same guards, reversed.
-- UPDATE `users` SET `locked`=1, ... WHERE `id`=101 AND `locked`=0 LIMIT 1;
```

Run the file twice and the second run changes 0 rows.

## Tools

| Tool | What it writes | Undo |
|---|---|---|
| `set-column` | One guarded `UPDATE` per row. Skips rows already at the target. Values can be literals, `NULL`, `NOW()` or another column | Per-row `UPDATE` |
| `insert-if-missing` | `INSERT ... WHERE NOT EXISTS` on the key you name, optionally copied from an existing row | `DELETE` by key |
| `delete-rows` | One guarded `DELETE` per row, children first. `refuse_if` queries stop the plan when something still points at the rows | The backup's `restore.sql` |

## Use

```bash
pip install git+https://github.com/Brayanketchup/sql-fix-kit.git
cp sqlfix.example.ini ~/.sqlfix.ini        # host, user, database; a SELECT-only user is best

sqlfix set-column examples/set-column.json plan      # writes fix.sql, manifest.json, report.md
sqlfix set-column examples/set-column.json backup    # saves the rows: .xlsx to read, restore.sql to put back
# you: run section 0, compare with its expect line, run the sections
sqlfix set-column examples/set-column.json verify    # re-reads every row and compares
```

A job is a small JSON file. See [`examples/`](examples/); `examples/schema.sql` creates the demo tables they use.

## What keeps it safe

- **Read-only, twice.** Each query must parse as a single `SELECT`, and it runs in a `READ ONLY` transaction that is rolled back.
- **A real scanner, not a pattern match.** `'#FFF'` is not a comment, a `;` inside a string doesn't end a statement, and `/*! ... */`, which MySQL executes, is refused.
- **Guards you can't comment out.** A job's own `where` text may not contain `;`, comments or unbalanced parentheses.
- **NULL-safe guards.** An old value of `NULL` becomes `IS NULL`, not `= NULL`.
- **The undo survives.** Planning again moves the earlier package to `previous 1/` instead of overwriting it.

## Limits

- MySQL and MariaDB only.
- `FLOAT` and `DOUBLE` columns rarely equal their printed value, so a guard on one can match 0 rows. That fails safe: nothing changes.
- String literals assume the default `sql_mode` (no `NO_BACKSLASH_ESCAPES`).
- `restore.sql` puts deleted rows back. It doesn't undo triggers or cascades.

## Tests

```bash
python -m unittest discover -s tests -t .
```

These run offline. CI also runs the three example jobs against a real MySQL 8.4: plan, backup, run, verify, run again, undo, and compare every table with how it started.

## License

MIT
