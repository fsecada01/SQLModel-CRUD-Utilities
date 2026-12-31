"""A value that cannot be assigned leaves nothing behind on the session.

Each scenario catches the error, goes on with the same session, and reads the
result through a second connection.
"""

import dataclasses
import inspect
import warnings
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import composite, deferred, selectinload
from sqlmodel import Field, Relationship, Session, SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

import sqlmodel_crud_utils as scu
from sqlmodel_crud_utils import a_sync, sync


class Shelf(SQLModel, table=True):
    __tablename__ = "assignment_shelf"

    id: int | None = Field(default=None, primary_key=True)
    name: str
    books: list["Book"] = Relationship(back_populates="shelf")


class Book(SQLModel, table=True):
    __tablename__ = "assignment_book"

    id: int | None = Field(default=None, primary_key=True)
    name: str
    code: str = "code"
    blurb: str = "blurb"
    shelf_id: int | None = Field(
        default=None, foreign_key="assignment_shelf.id"
    )
    shelf: Shelf | None = Relationship(back_populates="books")


@dataclasses.dataclass
class Label:
    name: str
    code: str


with warnings.catch_warnings():
    warnings.simplefilter("ignore")  # replaces the column SQLModel mapped
    Book.__mapper__.add_property("blurb", deferred(Book.__table__.c.blurb))
Book.__mapper__.add_property("label", composite(Label, Book.name, Book.code))

BAD = {"no_such_field": 1}
BOOKS = [
    (1, "one", "code", "blurb", 1),
    (2, "two", "code", "blurb", 2),
]


async def _await(value):
    return await value if inspect.isawaitable(value) else value


class _SyncBlock:
    def __init__(self, session):
        self._cm = scu.transaction(session)

    async def __aenter__(self):
        return self._cm.__enter__()

    async def __aexit__(self, *exc):
        return self._cm.__exit__(*exc)


class _NoBlock:
    """Commits at the end, as a caller without ``transaction()`` would."""

    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        if exc[0] is None:
            await _await(self._session.commit())


@pytest.fixture(params=["plain", "block"])
def place(request):
    return request.param


@pytest_asyncio.fixture(params=["sync", "async"])
async def db(request, tmp_path, place):
    path = tmp_path / "assignment.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as seed:
        seed.add_all([Shelf(id=1, name="s1"), Shelf(id=2, name="s2")])
        seed.commit()
        for id_, name, _, _, shelf_id in BOOKS:
            seed.add(Book(id=id_, name=name, shelf_id=shelf_id))
        seed.commit()

    def books():
        with engine.connect() as conn:
            found = conn.execute(
                text(
                    "select id, name, code, blurb, shelf_id"
                    " from assignment_book order by id"
                )
            )
            return [tuple(row) for row in found]

    def shelves():
        with engine.connect() as conn:
            found = conn.execute(
                text("select name from assignment_shelf order by id")
            )
            return list(found.scalars())

    if request.param == "sync":
        used = engine
        session, api, block = Session(engine), sync, _SyncBlock
    else:
        used = create_async_engine(f"sqlite+aiosqlite:///{path}")
        session, api = AsyncSession(used), a_sync
        block = scu.a_transaction
    yield SimpleNamespace(
        s=session,
        core=getattr(session, "sync_session", session),
        api=api,
        block=block if place == "block" else _NoBlock,
        books=books,
        shelves=shelves,
    )
    await _await(session.close())
    if used is not engine:
        await used.dispose()
    engine.dispose()


async def _load(db, model, id_, *options):
    stmnt = select(model).where(model.id == id_).options(*options)
    return (await _await(db.s.exec(stmnt))).one()


async def _fail_update(db, id_, data, model=Book):
    with pytest.raises(ValueError):
        await _await(db.api.update_row(id_, {**data, **BAD}, db.s, model))


async def _fail_create(db, model, data):
    with pytest.raises(ValueError):
        await _await(
            db.api.get_one_or_create(
                db.s,
                model,
                create_method_kwargs={**data, **BAD},
                name="half",
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["commit", "write", "update"])
async def test_no_column_is_saved(db, later):
    async with db.block(db.s):
        await _fail_update(db, 1, {"name": "half", "code": "half"})
        if later == "write":
            shelf = Shelf(name="s3")
            assert (await _await(db.api.write_row(shelf, db.s)))[0]
        elif later == "update":
            result = await _await(
                db.api.update_row(1, {"code": "new"}, db.s, Book)
            )
            assert result[0]

    code = "new" if later == "update" else "code"
    assert db.books() == [(1, "one", code, "blurb", 1), BOOKS[1]]


@pytest.mark.asyncio
async def test_other_pending_work_survives(db):
    other = await _load(db, Book, 2)
    async with db.block(db.s) as session:
        other.name = "kept"
        session.add(Shelf(name="s3"))
        await _fail_update(db, 1, {"name": "half"})

    assert db.books() == [BOOKS[0], (2, "kept", "code", "blurb", 2)]
    assert db.shelves() == ["s1", "s2", "s3"]


@pytest.mark.asyncio
@pytest.mark.parametrize("autoflush", [True, False])
async def test_earlier_change_to_the_same_row_survives(db, autoflush):
    db.core.autoflush = autoflush
    row = await _load(db, Book, 1)
    async with db.block(db.s):
        row.name = "kept"
        await _fail_update(db, 1, {"name": "half", "code": "half"})

    assert db.books() == [(1, "kept", "code", "blurb", 1), BOOKS[1]]


@pytest.mark.asyncio
async def test_expired_row(db):
    row = await _load(db, Book, 1)
    db.s.expire(row)
    async with db.block(db.s):
        await _fail_update(db, 1, {"name": "half"})
    assert db.books() == BOOKS


@pytest.mark.asyncio
async def test_unloaded_column(db):
    async with db.block(db.s):
        await _fail_update(db, 1, {"blurb": "half"})
    assert db.books() == BOOKS


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True])
async def test_column_of_a_composite(db, read):
    row = await _load(db, Book, 1)
    if read:
        assert row.label == Label("one", "code")
    async with db.block(db.s):
        await _fail_update(db, 1, {"name": "half"})
    assert db.books() == BOOKS


@pytest.mark.asyncio
async def test_row_keeps_its_values_in_memory(db, place):
    if place == "block":
        pytest.skip("the savepoint expires the row")
    row = await _load(db, Book, 1)
    await _fail_update(db, 1, {"name": "half", "blurb": "half"})
    assert (row.name, row.code) == ("one", "code")
    assert not db.s.is_modified(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", ["both", "row", "shelf", "neither"])
@pytest.mark.parametrize("later", ["commit", "write"])
async def test_many_to_one(db, loaded, later):
    held = []
    if loaded in ("both", "row"):
        held.append(await _load(db, Book, 1, selectinload(Book.shelf)))
    options = []
    if loaded in ("both", "shelf"):
        options = [selectinload(Shelf.books)]
    target = await _load(db, Shelf, 2, *options)
    async with db.block(db.s):
        await _fail_update(db, 1, {"shelf": target, "name": "half"})
        if later == "write":
            assert (await _await(db.api.write_row(target, db.s)))[0]

    assert db.books() == BOOKS
    assert len(held) == (loaded in ("both", "row"))


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["commit", "write"])
async def test_new_related_object(db, later):
    target = Shelf(name="s3")
    async with db.block(db.s):
        await _fail_update(db, 1, {"shelf": target})
        if later == "write":
            assert (await _await(db.api.write_row(target, db.s)))[0]

    assert db.books() == BOOKS
    assert db.shelves() == ["s1", "s2"] + ["s3"] * (later == "write")


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("loaded", [False, True])
async def test_collection(db, loaded, pending):
    """Replacing a collection also moves its items to and from the row."""
    if db.api is a_sync and not loaded:
        pytest.skip("an unloaded collection cannot be replaced")
    db.core.autoflush = not pending
    options = [selectinload(Shelf.books)] if loaded else []
    held = [await _load(db, Shelf, i, *options) for i in (1, 2)]
    moved = await _load(db, Book, 2)
    async with db.block(db.s):
        if pending:
            moved.name = "kept"
        books = [moved, Book(name="new")]
        await _fail_update(db, 1, {"name": "half", "books": books}, Shelf)

    name = "kept" if pending else "two"
    assert db.books() == [BOOKS[0], (2, name, "code", "blurb", 2)]
    assert db.shelves() == ["s1", "s2"]
    assert len(held) == 2


@pytest.mark.asyncio
async def test_earlier_move_of_a_related_object_survives(db):
    db.core.autoflush = False
    held = [
        await _load(db, Shelf, i, selectinload(Shelf.books)) for i in (1, 2)
    ]
    book = await _load(db, Book, 2, selectinload(Book.shelf))
    async with db.block(db.s) as session:
        third = Shelf(name="s3", books=[])
        session.add(third)
        book.shelf = third
        await _fail_update(db, 1, {"books": [book]}, Shelf)

    assert db.books() == [BOOKS[0], (2, "two", "code", "blurb", 3)]
    assert len(held) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", [False, True])
@pytest.mark.parametrize("later", ["commit", "write"])
async def test_get_one_or_create_with_a_parent(db, loaded, later):
    options = [selectinload(Shelf.books)] if loaded else []
    shelf = await _load(db, Shelf, 1, *options)
    async with db.block(db.s):
        await _fail_create(db, Book, {"shelf": shelf})
        if later == "write":
            assert (await _await(db.api.write_row(shelf, db.s)))[0]

    assert db.books() == BOOKS


@pytest.mark.asyncio
async def test_get_one_or_create_with_children(db):
    book = await _load(db, Book, 1, selectinload(Book.shelf))
    async with db.block(db.s):
        await _fail_create(db, Shelf, {"books": [book]})

    assert db.books() == BOOKS
    assert db.shelves() == ["s1", "s2"]


@pytest.mark.asyncio
async def test_successful_assignment_is_saved(db):
    target = await _load(db, Shelf, 2, selectinload(Shelf.books))
    async with db.block(db.s):
        data = {"name": "new", "shelf": target}
        assert (await _await(db.api.update_row(1, data, db.s, Book)))[0]

    assert db.books() == [(1, "new", "code", "blurb", 2), BOOKS[1]]
