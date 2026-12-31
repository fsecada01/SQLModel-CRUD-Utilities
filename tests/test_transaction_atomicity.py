"""Write helpers inside ``transaction()`` / ``a_transaction()`` (ADR-0019).

Every scenario runs against the sync and the async API. Results are checked
through a second connection, so uncommitted rows are not counted.
"""

import asyncio
import inspect
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import Column, String, create_engine, event, insert
from sqlalchemy.ext.asyncio import (
    async_scoped_session,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlmodel import Field, Relationship, Session, SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

import sqlmodel_crud_utils as scu
from sqlmodel_crud_utils import a_sync, sync
from sqlmodel_crud_utils.transactions import (
    _in_autocommit,
    a_savepoint,
    savepoint,
)


class Account(SQLModel, table=True):
    __tablename__ = "atomicity_account"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True)


class Fragile(SQLModel, table=True):
    """A duplicate ``code`` makes SQLite roll back the whole transaction."""

    __tablename__ = "atomicity_fragile"

    id: int | None = Field(default=None, primary_key=True)
    code: str = Field(
        sa_column=Column(
            String, unique=True, sqlite_on_conflict_unique="ROLLBACK"
        )
    )


class Team(SQLModel, table=True):
    __tablename__ = "atomicity_team"

    id: int | None = Field(default=None, primary_key=True)
    members: list["Member"] = Relationship()


class Member(SQLModel, table=True):
    __tablename__ = "atomicity_member"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    team_id: int | None = Field(default=None, foreign_key="atomicity_team.id")


class Abort(Exception):
    pass


async def _await(value):
    return await value if inspect.isawaitable(value) else value


class _SyncBlock:
    """Lets the scenarios use ``async with`` for the sync manager too."""

    def __init__(self, session):
        self._cm = scu.transaction(session)

    async def __aenter__(self):
        return self._cm.__enter__()

    async def __aexit__(self, *exc):
        return self._cm.__exit__(*exc)


@pytest_asyncio.fixture(params=["sync", "async"])
async def env(request, tmp_path):
    path = tmp_path / "atomicity.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as seed:
        seed.add(Account(id=1, name="seed"))
        seed.commit()

    def names():
        with Session(engine) as other:
            return sorted(other.exec(select(Account.name)).all())

    if request.param == "sync":
        with Session(engine) as session:
            yield SimpleNamespace(
                api=sync, s=session, block=_SyncBlock, names=names
            )
    else:
        a_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with AsyncSession(a_engine) as session:
            yield SimpleNamespace(
                api=a_sync, s=session, block=scu.a_transaction, names=names
            )
        await a_engine.dispose()
    engine.dispose()


WRITES = {
    "write_row": lambda e: e.api.write_row(Account(name="new"), e.s),
    "insert_data_rows": lambda e: e.api.insert_data_rows(
        [Account(name="new"), Account(name="new2")], e.s
    ),
    "insert_data_rows_generator": lambda e: e.api.insert_data_rows(
        (Account(name=n) for n in ("new", "new2")), e.s
    ),
    "get_one_or_create": lambda e: e.api.get_one_or_create(
        e.s, Account, name="new"
    ),
    "update_row": lambda e: e.api.update_row(1, {"name": "new"}, e.s, Account),
    "delete_row": lambda e: e.api.delete_row(1, e.s, Account),
    "bulk_update_rows": lambda e: e.api.bulk_update_rows(
        [1], {"name": "new"}, e.s, Account
    ),
    "delete_rows_within_id_list": lambda e: e.api.delete_rows_within_id_list(
        [1], e.s, Account
    ),
    "bulk_upsert_mappings": lambda e: e.api.bulk_upsert_mappings(
        [{"id": 1, "name": "new"}], e.s, Account
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES.keys())
async def test_exception_after_helper_rolls_back(env, write):
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s):
            await _await(write(env))
            assert env.names() == ["seed"]  # nothing committed yet
            raise Abort

    assert env.names() == ["seed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES.keys())
async def test_block_commits_helper_writes(env, write):
    async with env.block(env.s):
        await _await(write(env))

    assert env.names() != ["seed"]


@pytest.mark.asyncio
async def test_row_is_usable_inside_the_block(env):
    async with env.block(env.s) as tx:
        ok, row = await _await(env.api.write_row(Account(name="a"), tx))
        assert ok and row.id is not None
        ok, row = await _await(
            env.api.update_row(row.id, {"name": "b"}, tx, Account)
        )
        assert ok and row.name == "b"

    assert env.names() == ["b", "seed"]


@pytest.mark.asyncio
async def test_failed_helper_undoes_only_its_own_write(env):
    async with env.block(env.s) as tx:
        assert (await _await(env.api.write_row(Account(name="a"), tx)))[0]
        failed = await _await(env.api.write_row(Account(name="a"), tx))
        assert failed == (False, None)
        ok, row = await _await(
            env.api.update_row(1, {"name": "a"}, tx, Account)
        )
        assert ok is False and row is not None
        status, info = await _await(
            env.api.insert_data_rows([Account(name="a"), Account(name="b")], tx)
        )
        assert status is True
        assert [len(info["success"]), len(info["failed"])] == [1, 1]
        with pytest.raises(Exception, match="UNIQUE"):
            await _await(
                env.api.bulk_update_rows([1], {"name": "a"}, tx, Account)
            )

    assert env.names() == ["a", "b", "seed"]


@pytest.mark.asyncio
async def test_raising_on_a_failed_helper_abandons_the_block(env):
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            await _await(env.api.write_row(Account(name="a"), tx))
            ok, _ = await _await(env.api.write_row(Account(name="a"), tx))
            if not ok:
                raise Abort

    assert env.names() == ["seed"]


@pytest.mark.asyncio
async def test_failure_of_earlier_pending_work_ends_the_block(env):
    """The helper cannot report this as its own failure and carry on."""
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            await _await(env.api.write_row(Account(name="a"), tx))
            tx.add(Account(name="seed"))
            await _await(env.api.write_row(Account(name="b"), tx))

    assert env.names() == ["seed"]


@pytest.mark.asyncio
async def test_transaction_lost_in_the_database_ends_the_block(env):
    """Some database errors end the whole transaction, savepoint included."""
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            await _await(env.api.write_row(Account(name="a"), tx))
            await _await(env.api.write_row(Fragile(code="x"), tx))
            await _await(env.api.write_row(Fragile(code="x"), tx))
            await _await(env.api.write_row(Account(name="b"), tx))

    assert env.names() == ["seed"]


@pytest.mark.asyncio
async def test_unknown_field_still_raises(env):
    async with env.block(env.s) as tx:
        await _await(env.api.write_row(Account(name="a"), tx))
        with pytest.raises(ValueError):
            await _await(env.api.update_row(1, {"nope": 1}, tx, Account))

    assert env.names() == ["a", "seed"]


@pytest.mark.asyncio
async def test_failed_history_read_keeps_earlier_writes(env):
    async with env.block(env.s) as tx:
        await _await(env.api.write_row(Account(name="a"), tx))
        # The change_history table does not exist.
        found = await _await(env.api.get_change_history(tx, Account, 1))
        assert found == (False, [])

    assert env.names() == ["a", "seed"]


@pytest.mark.asyncio
async def test_helpers_commit_again_after_the_block(env):
    async with env.block(env.s):
        pass
    await _await(env.api.write_row(Account(name="after"), env.s))
    assert env.names() == ["after", "seed"]

    with pytest.raises(scu.TransactionError):
        async with env.block(env.s):
            raise Abort
    await _await(env.api.write_row(Account(name="after2"), env.s))
    assert env.names() == ["after", "after2", "seed"]


@pytest.mark.asyncio
async def test_cancellation_rolls_back_and_is_not_wrapped(env):
    with pytest.raises(asyncio.CancelledError):
        async with env.block(env.s) as tx:
            await _await(env.api.write_row(Account(name="a"), tx))
            raise asyncio.CancelledError

    await _await(env.s.commit())
    assert env.names() == ["seed"]


@pytest.fixture
def cache():
    scu.configure_cache(scu.InMemoryCache())
    yield
    scu.configure_cache(None)


async def _cached_name(env):
    _, row = await _await(env.api.get_row(1, env.s, Account, use_cache=True))
    return row.name


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_cache_inside_and_after_the_block(env, cache, bulk):
    assert await _cached_name(env) == "seed"
    async with env.block(env.s) as tx:
        if bulk:
            await _await(
                env.api.bulk_update_rows([1], {"name": "new"}, tx, Account)
            )
        else:
            await _await(env.api.update_row(1, {"name": "new"}, tx, Account))
        # A later failure must not forget which models were written.
        await _await(env.api.write_row(Account(id=1, name="x"), tx))
        assert await _cached_name(env) == "new"

    assert await _cached_name(env) == "new"


@pytest.mark.asyncio
async def test_rolled_back_value_is_not_cached(env, cache):
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            await _await(env.api.update_row(1, {"name": "new"}, tx, Account))
            assert await _cached_name(env) == "new"
            raise Abort

    assert await _cached_name(env) == "seed"


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_failed_write_of_a_modified_row_keeps_earlier_writes(env, bulk):
    """The row is already in the session, so any flush would write it."""
    async with env.block(env.s) as tx:
        _, row = await _await(env.api.write_row(Account(name="a"), tx))
        row.name = "seed"
        if bulk:
            other = Account(name="b")
            _, info = await _await(env.api.insert_data_rows([other, row], tx))
            assert other in info["success"]
        else:
            result = await _await(env.api.write_row(row, tx))
            assert result == (False, None)

    assert env.names() == (["a", "b", "seed"] if bulk else ["a", "seed"])


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_failed_write_of_a_pending_row_keeps_earlier_writes(env, bulk):
    async with env.block(env.s) as tx:
        await _await(env.api.write_row(Account(name="a"), tx))
        row = Account(name="seed")
        tx.add(row)
        if bulk:
            result = await _await(env.api.insert_data_rows([row], tx))
            assert result == (False, {"success": [], "failed": [row]})
        else:
            result = await _await(env.api.write_row(row, tx))
            assert result == (False, None)

    assert env.names() == ["a", "seed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["taken", "free"])
async def test_row_pending_through_a_relationship(env, name):
    """Appending to a loaded collection puts the row in the session."""
    async with env.block(env.s) as tx:
        await _await(env.api.write_row(Account(name="a"), tx))
        await _await(env.api.write_row(Member(name="taken"), tx))
        team = Team(members=[])
        await _await(env.api.write_row(team, tx))
        row = Member(name=name)
        team.members.append(row)
        ok, _ = await _await(env.api.write_row(row, tx))
        assert ok is (name == "free")
        if ok:
            assert row.team_id == team.id

    assert env.names() == ["a", "seed"]


@pytest.mark.asyncio
async def test_saved_pending_and_modified_rows_are_written(env):
    async with env.block(env.s) as tx:
        _, row = await _await(env.api.write_row(Account(name="a"), tx))
        row.name = "a2"
        assert (await _await(env.api.write_row(row, tx)))[0]
        pending = Account(name="b")
        tx.add_all([pending, Account(name="unrelated")])
        assert (await _await(env.api.write_row(pending, tx)))[0]

    assert env.names() == ["a2", "b", "seed", "unrelated"]


@pytest.mark.asyncio
async def test_failure_that_drops_unrelated_pending_work_ends_the_block(env):
    """Unflushed work cannot be told apart from the row that failed."""
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            await _await(env.api.write_row(Account(name="a"), tx))
            row = Account(name="seed")
            tx.add_all([Account(name="unrelated"), row])
            await _await(env.api.write_row(row, tx))

    assert env.names() == ["seed"]


@pytest.mark.asyncio
async def test_cache_is_invalidated_when_a_partly_committed_block_fails(
    env, cache
):
    assert await _cached_name(env) == "seed"
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            await _await(env.api.update_row(1, {"name": "new"}, tx, Account))
            await _await(tx.commit())
            raise Abort

    assert env.names() == ["new"]
    assert await _cached_name(env) == "new"


@pytest.mark.asyncio
async def test_timeout_that_drops_unrelated_pending_work_ends_the_block(env):
    if env.api is sync:
        pytest.skip("covered by the interrupt test")
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            row = Account(name="slow")
            tx.add_all([Account(name="unrelated"), row])

            async def slow_write():
                async with a_savepoint(tx, Account, rows=[row]):
                    await asyncio.sleep(30)

            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(slow_write(), 0.05)
            await _await(env.api.write_row(Account(name="later"), tx))

    assert env.names() == ["seed"]


@pytest.mark.asyncio
async def test_interrupt_that_drops_unrelated_pending_work_ends_the_block(env):
    with pytest.raises(scu.TransactionError):
        async with env.block(env.s) as tx:
            row = Account(name="slow")
            tx.add_all([Account(name="unrelated"), row])
            with pytest.raises(KeyboardInterrupt):
                if env.api is sync:
                    with savepoint(tx, Account, rows=[row]):
                        raise KeyboardInterrupt
                else:
                    async with a_savepoint(tx, Account, rows=[row]):
                        raise KeyboardInterrupt

    assert env.names() == ["seed"]


@pytest_asyncio.fixture(params=["sync", "async"])
async def scoped(request, tmp_path):
    """Like ``env``, with a scoped session and access to its engine."""
    path = tmp_path / "scoped.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)

    def names():
        with Session(engine) as other:
            return sorted(other.exec(select(Account.name)).all())

    if request.param == "sync":
        session = scoped_session(sessionmaker(engine, class_=Session))
        yield SimpleNamespace(
            api=sync, s=session, block=_SyncBlock, names=names
        )
        session.remove()
    else:
        a_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        session = async_scoped_session(
            async_sessionmaker(a_engine, class_=AsyncSession),
            scopefunc=asyncio.current_task,
        )
        yield SimpleNamespace(
            api=a_sync, s=session, block=scu.a_transaction, names=names
        )
        await session.remove()
        await a_engine.dispose()
    engine.dispose()


@pytest.mark.asyncio
async def test_scoped_session(scoped):
    # The scope is the current task, so everything runs in this one.
    async with scoped.block(scoped.s) as tx:
        assert (await _await(scoped.api.write_row(Account(name="a"), tx)))[0]
        assert scoped.names() == []
        row = Account(name="a")
        tx.add(row)
        result = await _await(scoped.api.write_row(row, tx))
        assert result == (False, None)

    assert scoped.names() == ["a"]


def _no_driver_begin(dbapi_connection, _record):
    dbapi_connection.isolation_level = None


AUTOCOMMIT = {
    "level": {"isolation_level": "AUTOCOMMIT"},
    "level-lowercase": {"isolation_level": "autocommit"},
    "option": {"execution_options": {"isolation_level": "AUTOCOMMIT"}},
    "option-lowercase": {
        "execution_options": {"isolation_level": "autocommit"}
    },
    "driver-level": {"connect_args": {"isolation_level": None}},
    "driver-autocommit": {"connect_args": {"autocommit": True}},
    "listener": {},
}


@pytest.fixture(params=["sync", "async"])
def mode(request):
    return request.param


@pytest.fixture(params=list(AUTOCOMMIT))
def autocommit_args(request):
    if request.param == "driver-autocommit" and sys.version_info < (3, 12):
        pytest.skip("sqlite3 has no autocommit argument")
    return AUTOCOMMIT[request.param]


@pytest_asyncio.fixture
async def database(tmp_path, mode):
    """Opens engines on SQLite files, and reads the files independently.

    Without engine arguments, a ``connect`` listener turns the driver's own
    transactions off.
    """
    engines = []

    def connect(name, **args):
        path = tmp_path / f"{name}.sqlite"
        plain = create_engine(f"sqlite:///{path}")
        SQLModel.metadata.create_all(plain)
        plain.dispose()
        if mode == "sync":
            engine = create_engine(f"sqlite:///{path}", **args)
        else:
            engine = create_async_engine(f"sqlite+aiosqlite:///{path}", **args)
        engines.append(engine)
        if not args:
            event.listen(
                getattr(engine, "sync_engine", engine),
                "connect",
                _no_driver_begin,
            )
        return engine

    def rows(name, column=Account.name):
        engine = create_engine(f"sqlite:///{tmp_path / name}.sqlite")
        with Session(engine) as other:
            found = sorted(other.exec(select(column)).all())
        engine.dispose()
        return found

    yield SimpleNamespace(
        connect=connect,
        rows=rows,
        api=sync if mode == "sync" else a_sync,
        block=_SyncBlock if mode == "sync" else scu.a_transaction,
        session=Session if mode == "sync" else AsyncSession,
    )
    for engine in engines:
        await _await(engine.dispose())


async def _write_with_helper(api, tx):
    await _await(api.write_row(Account(name="a"), tx))


async def _write_many_with_helper(api, tx):
    await _await(api.insert_data_rows([Account(name="a")], tx))


async def _write_with_session(api, tx):
    tx.add(Account(name="a"))


async def _write_with_statement(api, tx):
    await _await(tx.exec(insert(Account).values(name="a")))


async def _write_after_ignored_error(api, tx):
    try:
        await _await(tx.exec(select(Account)))
    except RuntimeError:
        pass
    await _await(api.write_row(Account(name="a"), tx))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "write",
    [
        _write_with_helper,
        _write_many_with_helper,
        _write_with_session,
        _write_with_statement,
        _write_after_ignored_error,
    ],
)
async def test_autocommit_connection_is_refused(
    database, autocommit_args, write
):
    session = database.session(database.connect("used", **autocommit_args))
    with pytest.raises(scu.TransactionError, match="autocommit") as caught:
        async with database.block(session) as tx:
            await write(database.api, tx)
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert database.rows("used") == []

    # Only the block is refused.
    row = Account(name="outside")
    assert (await _await(database.api.write_row(row, session)))[0]
    await _await(session.close())
    assert database.rows("used") == ["outside"]


@pytest.mark.asyncio
async def test_open_autocommit_connection_is_refused_on_entry(
    database, autocommit_args
):
    session = database.session(database.connect("used", **autocommit_args))
    await _await(session.exec(select(Account)))
    entered = False
    with pytest.raises(scu.TransactionError, match="autocommit"):
        async with database.block(session):
            entered = True
    await _await(session.close())
    assert not entered


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [Account, Fragile])
async def test_one_autocommit_bind_is_refused(database, first):
    session = database.session(
        binds={
            Account: database.connect("plain", connect_args={"timeout": 5}),
            Fragile: database.connect("auto", isolation_level="AUTOCOMMIT"),
        }
    )
    writes = [Account(name="a"), Fragile(code="f")]
    if first is Fragile:
        writes.reverse()
    with pytest.raises(scu.TransactionError, match="autocommit"):
        async with database.block(session) as tx:
            for row in writes:
                await _await(database.api.write_row(row, tx))
    await _await(session.close())
    assert database.rows("plain") == []
    assert database.rows("auto", Fragile.code) == []


@pytest.mark.asyncio
async def test_explicit_begin_on_sqlite_is_not_refused(database):
    """SQLAlchemy's documented recipe: a ``begin`` listener sends ``BEGIN``
    in place of the driver."""
    engine = database.connect("used")
    event.listen(
        getattr(engine, "sync_engine", engine),
        "begin",
        lambda conn: conn.exec_driver_sql("BEGIN"),
    )
    session = database.session(engine)
    await _await(session.exec(select(Account)))
    async with database.block(session) as tx:
        assert (await _await(database.api.write_row(Account(name="a"), tx)))[0]
    with pytest.raises(scu.TransactionError):
        async with database.block(session) as tx:
            await _await(database.api.write_row(Account(name="b"), tx))
            raise Abort
    await _await(session.close())
    assert database.rows("used") == ["a"]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize(
    "attributes, expected",
    [
        ({"autocommit": True}, True),  # psycopg, asyncpg, pyodbc, oracledb
        ({"autocommit": False}, False),
        ({"autocommit": 1}, True),
        # MySQL drivers: ``autocommit`` is the setter
        ({"get_autocommit": lambda: True, "autocommit": print}, True),
        ({"get_autocommit": lambda: False, "autocommit": print}, False),
        ({"autocommit": print, "autocommit_state": True}, True),  # pymssql
        ({}, False),
    ],
)
def test_driver_autocommit_detection(attributes, expected, wrapped):
    driver = SimpleNamespace(**attributes)
    conn = SimpleNamespace(
        dialect=SimpleNamespace(name="other"),
        connection=SimpleNamespace(
            dbapi_connection=SimpleNamespace() if wrapped else driver,
            driver_connection=driver,
        ),
        get_execution_options=dict,
    )
    assert _in_autocommit(conn) is expected


def test_unknown_driver_falls_back_to_the_configured_level():
    conn = SimpleNamespace(
        dialect=SimpleNamespace(name="other"),
        connection=SimpleNamespace(
            dbapi_connection=object(), driver_connection=object()
        ),
        get_execution_options=lambda: {"isolation_level": "autocommit"},
    )
    assert _in_autocommit(conn) is True
