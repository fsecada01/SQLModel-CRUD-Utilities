"""Transaction context managers for safe database operations.

This module provides context managers for handling database transactions with
automatic commit and rollback functionality. These utilities ensure that
database operations are properly committed on success or rolled back on error.
"""

from contextlib import (
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    contextmanager,
)
from typing import Any, AsyncGenerator, Generator

from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_scoped_session
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import scoped_session
from sqlmodel import Session
from sqlmodel.ext.asyncio.session import AsyncSession

from .cache import (
    TRANSACTION_WRITES,
    TransactionWrites,
    a_invalidate_written,
    invalidate_written,
    transaction_writes,
    written_models,
)
from .exceptions import TransactionError


@contextmanager
def _managed(
    session: Any, writes: TransactionWrites
) -> Generator[None, None, None]:
    """Mark ``session`` as inside a ``transaction()`` block (ADR-0019).

    While marked, the write helpers use savepoints instead of committing, and
    collect the models they write in ``writes``.
    """
    info = getattr(getattr(session, "sync_session", session), "info", None)
    if not isinstance(info, dict):  # a session double without ``info``
        yield
        return
    outer = info.get(TRANSACTION_WRITES)
    info[TRANSACTION_WRITES] = writes
    try:
        yield
    finally:
        if outer is None:
            info.pop(TRANSACTION_WRITES, None)
        else:
            info[TRANSACTION_WRITES] = outer


def _raise_if_lost(writes: TransactionWrites) -> None:
    """Stop the block from committing without writes that were lost."""
    if isinstance(writes.lost, Exception):
        raise writes.lost
    if writes.lost is not None:
        # The caller already handled the cancellation or interrupt itself.
        raise RuntimeError(
            "an interrupted write undid earlier work in the block"
        ) from writes.lost


def unscoped(session: Any) -> Any:
    """Return the session behind a scoped session proxy.

    The proxies lack ``run_sync``, and replacing ``flush`` on one does not
    reach the session.
    """
    if isinstance(session, (scoped_session, async_scoped_session)):
        return session.registry()
    return session


def _in_autocommit(conn: Any) -> bool:
    """Whether the database commits each statement sent through ``conn``.

    Asks the driver's connection, because the mode can be set through
    SQLAlchemy, driver arguments or a ``connect`` listener.
    """
    driver = conn.connection.driver_connection
    if conn.dialect.name == "sqlite":
        # aiosqlite keeps the sqlite3 connection in ``_conn``
        raw = getattr(driver, "_conn", driver)
        if getattr(raw, "autocommit", None) is True:
            return True  # its commit() and rollback() do nothing
        # The driver sends no BEGIN, but a ``begin`` listener may have.
        return getattr(driver, "isolation_level", "") is None and not getattr(
            driver, "in_transaction", True
        )
    for source in (conn.connection.dbapi_connection, driver):
        getter = getattr(source, "get_autocommit", None)
        if callable(getter):  # MySQL drivers: ``autocommit`` is the setter
            return bool(getter())
        for name in ("autocommit", "autocommit_state"):
            value = getattr(source, name, None)
            if isinstance(value, int):
                return bool(value)
    level = conn.get_execution_options().get("isolation_level")
    return str(level).upper() == "AUTOCOMMIT"


@contextmanager
def _refuse_autocommit(
    session: Any, writes: TransactionWrites
) -> Generator[None, None, None]:
    """Raise when ``session`` uses a connection that is in autocommit mode.

    Connections that are already open are checked on entry, and others when
    the session first uses them, before it sends any statement. The block is
    also marked as lost, so that it fails even if the error is caught.
    """

    def check(conn: Any) -> None:
        if _in_autocommit(conn):
            writes.lost = RuntimeError(
                "transaction() and a_transaction() cannot roll back a "
                f"{conn.dialect.name} connection that is in autocommit mode; "
                "use an engine without autocommit"
            )
            raise writes.lost

    def after_begin(_session: Any, transaction: Any, conn: Any) -> None:
        if not transaction.nested:
            check(conn)

    session = unscoped(session)
    session = getattr(session, "sync_session", session)
    if not isinstance(session, OrmSession):  # a session double
        yield
        return
    current = session.get_transaction()
    if current is not None:
        # SQLAlchemy has no public list of a session's open connections.
        for conn in {entry[0] for entry in current._connections.values()}:
            if not (conn.closed or conn.invalidated):
                check(conn)
    event.listen(session, "after_begin", after_begin)
    try:
        yield
    finally:
        event.remove(session, "after_begin", after_begin)


def _unflushed_work(session: Session, rows: tuple) -> tuple[bool, bool]:
    """Return whether the session holds unflushed changes that are part of
    ``rows``, and whether it holds any others.

    An object whose only change is a new link to one of ``rows`` counts as
    part of them: ``parent.children.append(row)`` changes ``parent`` too.
    """
    own = {id(row) for row in rows}
    pending = [*session.new, *session.deleted]
    mine = any(id(obj) in own for obj in pending)
    others = any(id(obj) not in own for obj in pending)
    for obj in session.dirty:
        if id(obj) in own:
            mine = True
            continue
        for attr in sa_inspect(obj).attrs:
            added, _, deleted = attr.history
            if any(value is not None for value in deleted or ()) or any(
                id(value) not in own for value in added or ()
            ):
                others = True
            elif added:
                mine = True
    return mine, others


@contextmanager
def _hold_flush(session: Session) -> Generator[None, None, None]:
    """Keep ``begin_nested()`` from flushing before the savepoint exists."""
    override = vars(session).get("flush")
    session.flush = lambda *args, **kwargs: None  # type: ignore[method-assign]
    try:
        yield
    finally:
        del session.flush
        if override is not None:
            session.flush = override  # type: ignore[method-assign]


def _prepare_savepoint(
    session: Session, models: tuple, rows: tuple
) -> tuple[bool, bool]:
    """Flush earlier work and make sure a database transaction is open.

    The flush is skipped when it would write ``rows``: outside the savepoint
    their failure would undo the whole transaction. Returns whether it was
    skipped, and whether that left other work to be flushed with ``rows``.

    Python's ``sqlite3`` driver does not open a transaction for
    ``SAVEPOINT``. Without one, ``RELEASE`` of the first savepoint commits,
    so ``BEGIN`` is sent explicitly when needed.
    """
    conns = [
        session.connection(bind_arguments={"mapper": model}) for model in models
    ]
    mine, others = _unflushed_work(session, rows)
    if not mine:
        session.flush()
    for conn in conns:
        if conn.dialect.name != "sqlite":
            continue
        driver = conn.connection.driver_connection
        if not getattr(driver, "in_transaction", True):
            conn.exec_driver_sql("BEGIN")
    return mine, mine and others


def _savepoint_lost(error: BaseException) -> bool:
    """Whether the savepoint itself could not be released or rolled back.

    That happens when the first error made the database end the whole
    transaction, as a MySQL deadlock or a full SQLite disk does.
    """
    if not isinstance(error, DBAPIError):
        return False
    statement = (error.statement or "").lstrip().upper()
    return statement.startswith(("ROLLBACK", "RELEASE"))


@contextmanager
def savepoint(
    session: Session, *models: Any, rows: Any = ()
) -> Generator[None, None, None]:
    """Run the body in a savepoint inside ``transaction()``, else as is.

    ``rows`` are the objects the body writes. If they fail together with
    other unflushed work, which the savepoint then drops as well, the block
    is marked as lost.
    """
    writes = transaction_writes(session)
    if writes is None:
        yield
        return
    _raise_if_lost(writes)
    session = unscoped(session)
    held, mixed = _prepare_savepoint(session, models, tuple(rows))
    # A savepoint rollback clears the flush record, so keep it here first.
    writes.update(written_models(session))
    try:
        with ExitStack() as stack:
            if held:
                with _hold_flush(session):
                    stack.enter_context(session.begin_nested())
            else:
                stack.enter_context(session.begin_nested())
            yield
    except BaseException as e:  # cancellation drops the work as well
        if mixed or _savepoint_lost(e):
            writes.lost = e
        raise
    writes.update(written_models(session))


@contextmanager
def write_scope(
    session: Session, *models: Any, rows: Any = ()
) -> Generator[None, None, None]:
    """Finish the body's writes to ``models``.

    Commits and invalidates the cache, or, inside ``transaction()``, releases
    a savepoint and leaves both to the end of the block.
    """
    with savepoint(session, *models, rows=rows):
        yield
    writes = transaction_writes(session)
    if writes is None:
        session.commit()
        invalidate_written(session, *models)
    else:
        writes.update(models)


def undo_write(session: Session) -> None:
    """Undo a failed write; call from an ``except`` block.

    Inside ``transaction()`` the savepoint has already undone it. If the whole
    transaction was lost instead, the active exception is re-raised so that
    the block cannot commit without its earlier writes.
    """
    writes = transaction_writes(session)
    if writes is None:
        session.rollback()
    elif writes.lost or not session.is_active:
        raise


@asynccontextmanager
async def a_savepoint(
    session: AsyncSession, *models: Any, rows: Any = ()
) -> AsyncGenerator[None, None]:
    """Async form of ``savepoint``."""
    writes = transaction_writes(session)
    if writes is None:
        yield
        return
    _raise_if_lost(writes)
    session = unscoped(session)
    held, mixed = await session.run_sync(
        _prepare_savepoint, models, tuple(rows)
    )
    writes.update(written_models(session))
    try:
        async with AsyncExitStack() as stack:
            if held:
                with _hold_flush(session.sync_session):
                    await stack.enter_async_context(session.begin_nested())
            else:
                await stack.enter_async_context(session.begin_nested())
            yield
    except BaseException as e:  # cancellation drops the work as well
        if mixed or _savepoint_lost(e):
            writes.lost = e
        raise
    writes.update(written_models(session))


@asynccontextmanager
async def a_write_scope(
    session: AsyncSession, *models: Any, rows: Any = ()
) -> AsyncGenerator[None, None]:
    """Async form of ``write_scope``."""
    async with a_savepoint(session, *models, rows=rows):
        yield
    writes = transaction_writes(session)
    if writes is None:
        await session.commit()
        await a_invalidate_written(session, *models)
    else:
        writes.update(models)


async def a_undo_write(session: AsyncSession) -> None:
    """Async form of ``undo_write``."""
    writes = transaction_writes(session)
    if writes is None:
        await session.rollback()
    elif writes.lost or not session.is_active:
        raise


@contextmanager
def transaction(session: Session) -> Generator[Session, None, None]:
    """Context manager for synchronous database transactions.

    Automatically commits the transaction on successful completion or
    rolls back on any exception. The original exception is wrapped in a
    TransactionError to provide additional context while preserving the
    exception chain.

    Args:
        session: An active SQLModel Session instance

    Yields:
        Session: The same session instance for use within the context

    Raises:
        TransactionError: Wraps any exception that occurs during
            the transaction, with the original exception available
            via __cause__

    Example:
        Basic usage with automatic commit:

        >>> from sqlmodel import Session, create_engine
        >>> from sqlmodel_crud_utils import write_row, update_row
        >>> from sqlmodel_crud_utils.transactions import transaction
        >>>
        >>> engine = create_engine("sqlite:///database.db")
        >>> with Session(engine) as session:
        ...     with transaction(session) as tx:
        ...         ok, user = write_row(User(name="Alice"), tx)
        ...         if not ok:
        ...             raise ValueError("user not written")
        ...         update_row(
        ...             user.id, {"email": "alice@example.com"}, tx, User
        ...         )
        ...         # Automatically commits here if no exceptions

        Error handling with automatic rollback:

        >>> from sqlmodel import Session
        >>> from sqlmodel_crud_utils.transactions import transaction
        >>> from sqlmodel_crud_utils.exceptions import TransactionError
        >>>
        >>> with Session(engine) as session:
        ...     try:
        ...         with transaction(session) as tx:
        ...             ok, user = write_row(User(name="Bob"), tx)
        ...             # Some operation that fails
        ...             raise ValueError("Invalid email format")
        ...     except TransactionError as e:
        ...         print(f"Transaction failed: {e}")
        ...         print(f"Original error: {e.__cause__}")
        ...         # Database automatically rolled back

        Multiple operations in a single transaction:

        >>> with Session(engine) as session:
        ...     with transaction(session) as tx:
        ...         # All operations succeed together or all are rolled back
        ...         ok, user = write_row(User(name="Charlie"), tx)
        ...         if not ok:
        ...             raise ValueError("user not written")
        ...         ok, profile = write_row(Profile(user_id=user.id), tx)
        ...         if not ok:
        ...             raise ValueError("profile not written")

    Notes:
        - The session is committed only if no exceptions occur
        - Write helpers called with this session do not commit inside the
          block; each one runs in a savepoint and everything commits together
          at the end
        - A helper that fails still returns its failure value and undoes only
          its own write. Raise inside the block to abandon the whole
          transaction: ``ok, row = write_row(...)``, then
          ``if not ok: raise ...``
        - If that helper's row was already in the session together with other
          unflushed work, all of it is lost, so the block raises
          ``TransactionError``. Flush such work before calling the helper
        - Connections in autocommit mode are refused, however the mode was
          set, because their writes cannot be rolled back. The block raises
          ``TransactionError`` on entry if one is already open, else when the
          session first uses it
        - ``use_cache=True`` is ignored inside the block
        - Any exception triggers an automatic rollback before re-raising
        - The session remains usable after the context exits
        - Nested transactions are not supported; use savepoints instead
        - The session must not be in an existing transaction when entering
    """
    writes = TransactionWrites()
    try:
        with _refuse_autocommit(session, writes):
            with _managed(session, writes):
                yield session
            _raise_if_lost(writes)
            session.commit()
    except Exception as e:
        session.rollback()
        # Something in the block may have committed part of it.
        invalidate_written(session, *writes)
        raise TransactionError(f"Transaction failed: {e}") from e
    except BaseException:  # cancellation, KeyboardInterrupt
        session.rollback()
        invalidate_written(session, *writes)
        raise
    else:
        invalidate_written(session, *writes)


@asynccontextmanager
async def a_transaction(
    session: AsyncSession,
) -> AsyncGenerator[AsyncSession, None]:
    """Context manager for asynchronous database transactions.

    Asynchronous version of the transaction() context manager. Provides
    the same automatic commit/rollback behavior for async database
    operations.

    Args:
        session: An active AsyncSession instance from
            sqlmodel.ext.asyncio.session

    Yields:
        AsyncSession: The same session instance for use within the
            async context

    Raises:
        TransactionError: Wraps any exception that occurs during
            the transaction, with the original exception available
            via __cause__

    Example:
        Basic async usage with automatic commit:

        >>> from sqlmodel.ext.asyncio.session import AsyncSession
        >>> from sqlalchemy.ext.asyncio import create_async_engine
        >>> from sqlmodel_crud_utils import a_write_row, a_update_row
        >>> from sqlmodel_crud_utils.transactions import a_transaction
        >>>
        >>> engine = create_async_engine("sqlite+aiosqlite:///database.db")
        >>> async with AsyncSession(engine) as session:
        ...     async with a_transaction(session) as tx:
        ...         ok, user = await a_write_row(
        ...             User(name="Alice"), tx
        ...         )
        ...         if not ok:
        ...             raise ValueError("user not written")
        ...         await a_update_row(
        ...             user.id, {"email": "alice@example.com"},
        ...             tx, User
        ...         )
        ...         # Automatically commits here if no exceptions

        Error handling with automatic rollback:

        >>> from sqlmodel.ext.asyncio.session import AsyncSession
        >>> from sqlmodel_crud_utils.transactions import a_transaction
        >>> from sqlmodel_crud_utils.exceptions import TransactionError
        >>>
        >>> async with AsyncSession(engine) as session:
        ...     try:
        ...         async with a_transaction(session) as tx:
        ...             ok, user = await a_write_row(
        ...                 User(name="Bob"), tx
        ...             )
        ...             # Some async operation that fails
        ...             raise ValueError("Invalid email format")
        ...     except TransactionError as e:
        ...         print(f"Transaction failed: {e}")
        ...         print(f"Original error: {e.__cause__}")
        ...         # Database automatically rolled back

        Multiple async operations in a single transaction:

        >>> async with AsyncSession(engine) as session:
        ...     async with a_transaction(session) as tx:
        ...         # All operations succeed together or all are rolled back
        ...         ok, user = await a_write_row(User(name="Charlie"), tx)
        ...         if not ok:
        ...             raise ValueError("user not written")
        ...         ok, _ = await a_write_row(Profile(user_id=user.id), tx)
        ...         if not ok:
        ...             raise ValueError("profile not written")

        Using with FastAPI dependency injection:

        >>> from fastapi import Depends, FastAPI
        >>> from sqlmodel.ext.asyncio.session import AsyncSession
        >>> from sqlmodel_crud_utils.transactions import a_transaction
        >>>
        >>> app = FastAPI()
        >>>
        >>> async def get_session():
        ...     async with AsyncSession(
        ...         engine, expire_on_commit=False
        ...     ) as session:
        ...         yield session
        >>>
        >>> @app.post("/users")
        >>> async def create_user(
        ...     user_data: dict,
        ...     session: AsyncSession = Depends(get_session)
        ... ):
        ...     async with a_transaction(session) as tx:
        ...         ok, user = await a_write_row(User(**user_data), tx)
        ...         if not ok:
        ...             raise ValueError("user not written")
        ...         ok, _ = await a_write_row(
        ...             AuditLog(action="user_created"), tx
        ...         )
        ...         if not ok:
        ...             raise ValueError("audit log not written")
        ...     return user

    Notes:
        - The session is committed only if no exceptions occur
        - Write helpers called with this session do not commit inside the
          block; each one runs in a savepoint and everything commits together
          at the end
        - A helper that fails still returns its failure value and undoes only
          its own write. Raise inside the block to abandon the whole
          transaction: ``ok, row = await a_write_row(...)``, then
          ``if not ok: raise ...``
        - If that helper's row was already in the session together with other
          unflushed work, all of it is lost, so the block raises
          ``TransactionError``. Flush such work before calling the helper
        - Connections in autocommit mode are refused, however the mode was
          set, because their writes cannot be rolled back. The block raises
          ``TransactionError`` on entry if one is already open, else when the
          session first uses it
        - ``use_cache=True`` is ignored inside the block
        - Any exception triggers an automatic rollback before re-raising
        - The session remains usable after the context exits
        - Nested transactions are not supported; use savepoints instead
        - The session must not be in an existing transaction when entering
        - Works seamlessly with asyncio, FastAPI, and other async frameworks
    """
    writes = TransactionWrites()
    try:
        with _refuse_autocommit(session, writes):
            with _managed(session, writes):
                yield session
            _raise_if_lost(writes)
            await session.commit()
    except Exception as e:
        await session.rollback()
        # Something in the block may have committed part of it.
        await a_invalidate_written(session, *writes)
        raise TransactionError(f"Transaction failed: {e}") from e
    except BaseException:  # cancellation, KeyboardInterrupt
        await session.rollback()
        await a_invalidate_written(session, *writes)
        raise
    else:
        await a_invalidate_written(session, *writes)
