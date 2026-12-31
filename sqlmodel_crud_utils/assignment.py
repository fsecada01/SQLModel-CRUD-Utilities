"""All-or-nothing assignment of several attributes to one ORM object."""

from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import LoaderCallableStatus, Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.collections import collection_adapter

from sqlmodel_crud_utils.transactions import unscoped

_UNLOADED = LoaderCallableStatus.NO_VALUE


def _is_collection(state: Any, key: str) -> bool:
    relationship = state.mapper.relationships.get(key)
    return relationship is not None and bool(relationship.uselist)


def _set_items(state: Any, key: str, items: list) -> None:
    """Give a loaded collection these items, without events or history."""
    adapter = collection_adapter(state.dict[key])
    adapter.clear_without_event()
    for item in items:
        adapter.append_without_event(item)


def _unload(state: Any, key: str) -> None:
    """Drop the value and pending change of an attribute."""
    mapper = state.mapper
    stored = key in mapper.column_attrs or key in mapper.relationships
    if stored and state.persistent:
        state.session.expire(state.obj(), [key])
    else:
        state.dict.pop(key, None)
        state.committed_state.pop(key, None)


class _Snapshot:
    """The loaded values and pending changes of one object."""

    def __init__(self, obj: Any) -> None:
        self.state = state = sa_inspect(obj)
        self.obj = obj  # the state holds only a weak reference
        self.pending = dict(state.committed_state)
        self.values = {
            key: (
                list(collection_adapter(state.dict[key]))
                if _is_collection(state, key)
                else state.dict[key]
            )
            for key in state.mapper.attrs.keys()
            if key in state.dict
        }

    def restore(self) -> None:
        state = self.state
        for key in state.mapper.attrs.keys():
            if key not in self.values:
                if key in state.dict or key in state.committed_state:
                    _unload(state, key)
                continue
            if _is_collection(state, key):
                _set_items(state, key, self.values[key])
            else:
                state.dict[key] = self.values[key]
            if key in self.pending:
                state.committed_state[key] = self.pending[key]
            else:
                state.committed_state.pop(key, None)


def _discard_changes(obj: Any) -> None:
    """Undo every pending change of an object that had none before."""
    state = sa_inspect(obj)
    for key, original in list(state.committed_state.items()):
        if key not in state.dict or original is _UNLOADED:
            _unload(state, key)
        elif _is_collection(state, key):
            history = state.attrs[key].history
            _set_items(state, key, [*history.unchanged, *history.deleted])
            state.committed_state.pop(key)
        else:
            set_committed_value(obj, key, original)


def _related(data: dict) -> list:
    """The ORM objects among the values, also those inside collections."""
    found = []
    for value in data.values():
        if isinstance(value, dict):
            value = list(value.values())
        items = value if isinstance(value, (list, set, tuple)) else [value]
        for item in items:
            state = sa_inspect(item, raiseerr=False)
            if getattr(state, "is_instance", False):
                found.append(item)
    return found


def assign(obj: Any, data: dict, session: Any) -> None:
    """Set every attribute in ``data`` on ``obj``, or none of them.

    When a value is rejected, only what this call changed is undone: other
    pending work in the session, on ``obj`` too, is kept. Setting a
    relationship also changes the objects on its other side and can add new
    ones to the session, so those are put back as well.

    The values are put back without attribute events: events would run
    validators again, and cannot tell which parent a moved object came from.
    """
    session = unscoped(session)
    session = getattr(session, "sync_session", session)
    if not isinstance(session, Session):  # a session double
        for key, value in data.items():
            setattr(obj, key, value)
        return
    new = list(session.new)
    known = {
        id(item): _Snapshot(item)
        for item in [obj, *session.dirty, *new, *_related(data)]
    }
    # A lazy load during an assignment must not flush the ones before it.
    with session.no_autoflush:
        try:
            for key, value in data.items():
                setattr(obj, key, value)
        except BaseException:
            for snapshot in known.values():
                snapshot.restore()
            for item in session.dirty:
                if id(item) not in known:
                    _discard_changes(item)
            before = {id(item) for item in new}
            for item in list(session.new):
                if id(item) not in before and item in session:
                    session.expunge(item)
            raise
