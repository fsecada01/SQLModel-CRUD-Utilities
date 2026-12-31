"""Return values of the list helpers, and importing without side effects."""

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import ScalarResult
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import Field, Session, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

import sqlmodel_crud_utils as scu

REPO_ROOT = Path(__file__).resolve().parent.parent


class Label(SQLModel, table=True):
    __tablename__ = "return_values_label"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "labels.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Label(id=1, name="a"), Label(id=2, name="b")])
        session.commit()
    yield path, engine
    engine.dispose()


def _clashing():
    return [Label(name="a"), Label(name="b")]


def test_insert_data_rows_status_is_false_when_every_row_fails(db):
    with Session(db[1]) as session:
        status, info = scu.insert_data_rows(_clashing(), session)
    assert status is False
    assert info["success"] == [] and len(info["failed"]) == 2


@pytest.mark.asyncio
async def test_a_insert_data_rows_status_is_false_when_every_row_fails(db):
    engine = create_async_engine(f"sqlite+aiosqlite:///{db[0]}")
    async with AsyncSession(engine) as session:
        status, info = await scu.a_insert_data_rows(_clashing(), session)
    await engine.dispose()
    assert status is False
    assert info["success"] == [] and len(info["failed"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ids", "expected"), [([1, 2, 99], [1, 2]), ([98, 99], []), ([], [])]
)
async def test_id_list_success_matches_sync(db, ids, expected):
    with Session(db[1]) as session:
        ok, rows = scu.get_rows_within_id_list(ids, session, Label)
        assert (ok, [r.id for r in rows]) == (bool(expected), expected)

    engine = create_async_engine(f"sqlite+aiosqlite:///{db[0]}")
    async with AsyncSession(engine) as session:
        ok, rows = await scu.a_get_rows_within_id_list(ids, session, Label)
        assert ok is bool(expected)
        assert isinstance(rows, ScalarResult)  # unchanged return type
        assert [r.id for r in rows.unique().all()] == expected
    await engine.dispose()


def _run(tmp_path, code, **extra):
    env = {k: v for k, v in os.environ.items() if k != "SQL_DIALECT"}
    env.update(PYTHONPATH=str(REPO_ROOT), **extra)
    script = tmp_path / "app.py"
    script.write_text(code, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )


def test_import_does_not_change_the_environment(tmp_path):
    proc = _run(
        tmp_path,
        "import dotenv, os\n"
        "def fail(*a, **k): raise AssertionError('load_dotenv called')\n"
        "dotenv.load_dotenv = dotenv.main.load_dotenv = fail\n"
        "before = dict(os.environ)\n"
        "import sqlmodel_crud_utils\n"
        "assert dict(os.environ) == before\n",
    )
    assert proc.returncode == 0, proc.stderr


UPSERT = (
    "from sqlmodel import Field, SQLModel\n"
    "from sqlmodel_crud_utils import sync, utils\n"
    "class M(SQLModel, table=True):\n"
    "    id: int = Field(primary_key=True)\n"
)


def test_dialect_is_required_only_by_upsert(tmp_path):
    proc = _run(
        tmp_path,
        UPSERT
        + "utils.find_dotenv = lambda usecwd=False: ''\nsync.upsert(M)\n",
    )
    assert proc.returncode != 0
    assert "ValueError: The SQL_DIALECT environment variable" in proc.stderr


def test_dialect_from_dotenv_file_is_not_exported(tmp_path):
    settings = tmp_path / "settings.txt"
    settings.write_text("SQL_DIALECT=sqlite\nOTHER_SETTING=x\n")
    proc = _run(
        tmp_path,
        UPSERT + "import os\n"
        f"utils.find_dotenv = lambda usecwd=False: {str(settings)!r}\n"
        "assert 'sqlite' in type(sync.upsert(M)).__module__\n"
        "assert not {'SQL_DIALECT', 'OTHER_SETTING'} & set(os.environ)\n",
    )
    assert proc.returncode == 0, proc.stderr


def test_dialect_dotenv_lookup_uses_cwd(tmp_path):
    (tmp_path / ".env").write_text("SQL_DIALECT=sqlite\n", encoding="utf-8")
    proc = _run(
        tmp_path,
        UPSERT + "import os\n"
        "assert 'sqlite' in type(sync.upsert(M)).__module__\n"
        "assert 'SQL_DIALECT' not in os.environ\n",
    )
    assert proc.returncode == 0, proc.stderr


def test_dialect_dotenv_lookup_is_cached(tmp_path):
    (tmp_path / ".env").write_text("SQL_DIALECT=sqlite\n", encoding="utf-8")
    proc = _run(
        tmp_path,
        UPSERT + "import os\n"
        "calls = []\n"
        "orig_find = utils.find_dotenv\n"
        "def counting_find(*args, **kwargs):\n"
        "    calls.append((args, kwargs))\n"
        "    return orig_find(*args, **kwargs)\n"
        "utils.find_dotenv = counting_find\n"
        "assert 'sqlite' in type(sync.upsert(M)).__module__\n"
        "assert 'sqlite' in type(sync.upsert(M)).__module__\n"
        "assert calls == [((), {'usecwd': True})], calls\n"
        "os.environ['SQL_DIALECT'] = 'postgresql'\n"
        "assert 'postgresql' in type(sync.upsert(M)).__module__\n"
        "assert len(calls) == 1\n",
    )
    assert proc.returncode == 0, proc.stderr


def test_dialect_dotenv_miss_is_cached(tmp_path):
    proc = _run(
        tmp_path,
        UPSERT + "calls = []\n"
        "def counting_find(*args, **kwargs):\n"
        "    calls.append((args, kwargs))\n"
        "    return ''\n"
        "utils.find_dotenv = counting_find\n"
        "for _ in range(2):\n"
        "    try:\n"
        "        sync.upsert(M)\n"
        "    except ValueError:\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError('expected ValueError')\n"
        "assert calls == [((), {'usecwd': True})], calls\n",
    )
    assert proc.returncode == 0, proc.stderr


def test_a_transaction_fastapi_example_keeps_attrs_and_checks_audit_log():
    doc = scu.a_transaction.__doc__ or ""
    normalized = " ".join(
        ln.lstrip().removeprefix(">>>").removeprefix("...").strip()
        for ln in doc.splitlines()
    )
    assert "AsyncSession( engine, expire_on_commit=False )" in normalized
    assert "ok, _ = await a_write_row( AuditLog(" in normalized
    after_audit = normalized.split("AuditLog(", 1)[1]
    assert "if not ok:" in after_audit.split("return user", 1)[0]


def test_dialect_set_only_during_import_is_kept(tmp_path):
    proc = _run(
        tmp_path,
        "import os\n" + UPSERT + "del os.environ['SQL_DIALECT']\n"
        "assert 'sqlite' in type(sync.upsert(M)).__module__\n",
        SQL_DIALECT="sqlite",
    )
    assert proc.returncode == 0, proc.stderr


def test_readme_examples_use_the_real_signatures():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    writes = updates = 0
    for block in re.findall(r"```python\n(.*?)```", readme, re.S):
        # Some blocks use a bare ``async with``; a function body allows it.
        body = "".join(f"    {ln}\n" for ln in block.splitlines())
        for node in ast.walk(ast.parse("async def example():\n" + body)):
            if isinstance(node, ast.Assign):
                value = getattr(node.value, "value", node.value)
                name = getattr(getattr(value, "func", None), "id", "")
                if name in ("write_row", "a_write_row"):
                    writes += 1
                    assert isinstance(node.targets[0], ast.Tuple), block
            elif isinstance(node, ast.Call) and getattr(
                node.func, "id", ""
            ) in ("update_row", "a_update_row"):
                updates += 1
                assert node.args[2].id in ("tx", "session"), block
    assert writes and updates
