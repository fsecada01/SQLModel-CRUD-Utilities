# 0019. Run write helpers in savepoints inside transaction()

- Status: accepted (amends 0003 and 0012)
- Date: 2026-12-30

## Context
ADR-0003 left the helpers' own commits in place. `write_row`, `update_row` and the other write helpers therefore committed inside `transaction()`, and an exception later in the block could not undo them, although the documentation promised that all operations succeed or roll back together.

Helpers also report failure by returning a value, after calling `session.rollback()`. Inside a shared transaction that rollback would discard the caller's earlier writes without an error.

## Decision
- `transaction()` / `a_transaction()` mark the session through `session.info`. A helper called with a marked session runs in a savepoint and does not commit. Unmarked sessions behave as before.
- A failed helper rolls back its savepoint and returns its usual failure value. The block goes on; the caller raises to abandon it.
- If the failure cost the whole transaction (the session is inactive, or the savepoint could not be released or rolled back), the block raises `TransactionError` instead of committing what is left.
- Earlier unflushed work is flushed before the savepoint. When the helper's own row is already in the session (modified, added, or linked to a parent), that flush is held back until the savepoint is open, so the row's failure stays inside it. If other unflushed work is then lost with the row, the block raises `TransactionError`.
- On SQLite, `BEGIN` is sent before the first savepoint when the driver has no open transaction. Python's `sqlite3` driver does not do it for `SAVEPOINT`, and releasing an outermost savepoint commits.
- A connection in autocommit mode is refused: its writes cannot be rolled back, and PostgreSQL rejects `SAVEPOINT` there. The driver's connection is asked, not the configuration, because the mode can also come from driver arguments or a listener. Open connections are checked on entry and others on first use (`after_begin`), before any statement, so every bind of a session is covered. The error also marks the block as failed, so catching it does not let the block commit. On SQLite, a connection on which a `begin` listener has sent `BEGIN` is accepted.
- The cache is bypassed inside the block and the written models are invalidated when it ends, committed or not.

## Consequences
- Rows written in a block are invisible to other connections, and locks are held, until it ends.
- A block that ignores a failed status still commits its other writes, as before.
- One savepoint per helper call adds two statements. Bulk helpers use one per call.
- `transaction()` inside `transaction()` is still unsupported: the inner block commits.

## Alternatives considered
- Support autocommit connections by committing each helper's write inside the block: the block is then not atomic, and in a session with several binds the commit or rollback also reaches the transactional ones.
- Flush without a savepoint: a failed flush rolls back the whole transaction, so a returned failure would drop earlier writes.
- Raise from the helpers inside a block, or fail the block after any failed helper: safer by default, but it turns returned failures into exceptions for existing callers.
