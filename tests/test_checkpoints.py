from concurrent.futures import ThreadPoolExecutor

import psycopg
from psycopg.conninfo import make_conninfo

from invoice_agent.checkpoints import clear_checkpoints, open_checkpoints

TABLES = {"checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"}


def _tables(url):
    with psycopg.connect(url) as db:
        query = "SELECT schemaname, tablename FROM pg_tables WHERE tablename LIKE 'checkpoint%'"
        return set(db.execute(query).fetchall())


def test_the_checkpoints_have_their_own_schema(database_url):
    with open_checkpoints(database_url) as saver:
        assert saver.get_tuple({"configurable": {"thread_id": "case-001"}}) is None
    assert _tables(database_url) == {("workflow", name) for name in TABLES}


def test_many_can_open_a_new_database_at_once(database_url):
    def open_once(_):
        with open_checkpoints(database_url) as saver:
            return saver.get_tuple({"configurable": {"thread_id": "case-001"}})

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(open_once, range(8))) == [None] * 8


def test_other_options_in_the_address_are_kept(database_url):
    url = make_conninfo(database_url, options="-c statement_timeout=9000")
    with open_checkpoints(url) as saver, saver.conn.cursor() as cursor:
        assert cursor.execute("SHOW statement_timeout").fetchone() == {"statement_timeout": "9s"}
        assert cursor.execute("SHOW search_path").fetchone() == {"search_path": "workflow"}


def test_clearing_removes_only_the_checkpoints(database_url):
    clear_checkpoints(database_url)
    with open_checkpoints(database_url):
        pass
    with psycopg.connect(database_url) as db:
        db.execute("CREATE TABLE workflow.other (id int)")
    clear_checkpoints(database_url)
    assert _tables(database_url) == set()
    with psycopg.connect(database_url) as db:
        assert db.execute("SELECT count(*) FROM workflow.other").fetchone() == (0,)
    with open_checkpoints(database_url):
        pass
    assert len(_tables(database_url)) == 4
