import os
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from invoice_agent.storage import write_dataset


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    """A seed 7 dataset on disk. Tests only read it, because writing one takes seconds."""
    root = tmp_path_factory.mktemp("shared") / "data"
    write_dataset(root, 7)
    return root


@pytest.fixture
def database_url():
    """An empty database for one test, on the server that TEST_DATABASE_URL names."""
    server = os.environ.get("TEST_DATABASE_URL")
    if not server:
        if os.environ.get("CI"):
            pytest.fail("CI has to set TEST_DATABASE_URL, so that no database test is skipped.")
        pytest.skip("set TEST_DATABASE_URL to run")
    name = f"test_{uuid4().hex}"
    with psycopg.connect(server, autocommit=True, connect_timeout=3) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(server, dbname=name)
        finally:
            connection.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )
