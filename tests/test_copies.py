import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest
from builders import OFF, PDF

from invoice_agent import copies as copies_module
from invoice_agent.cases import DatabaseProblem
from invoice_agent.copies import Busy, Copies, NoCopy
from invoice_agent.demo_cases import load_demo_cases

INVENTED = "0123456789abcdef" * 2


@pytest.fixture
def copies(database_url):
    copies = Copies(database_url)
    copies.create_tables()
    return copies


def _run(url, statement, values=None):
    with psycopg.connect(url) as connection:
        cursor = connection.execute(statement, values)
        return cursor.fetchall() if cursor.description else None


def _age(url, copy_id, age):
    changed = "UPDATE demo.copies SET created_at = now() - %s::interval WHERE copy_id = %s"
    _run(url, changed, (age, copy_id))


def _ids(url):
    return {copy_id for (copy_id,) in _run(url, "SELECT copy_id FROM demo.copies")}


def _schemas(url):
    rows = _run(url, r"SELECT nspname FROM pg_namespace WHERE nspname LIKE 'copy\_%'")
    return {name for (name,) in rows}


def _at_once(*calls):
    """Run the calls at the same moment. Return what each one gave or raised."""
    barrier = Barrier(len(calls))

    def run(call):
        barrier.wait()
        try:
            return call()
        except Exception as error:
            return error

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


def test_each_copy_is_private(copies):
    stores = [copies.open(copies.start()) for _ in range(2)]
    for store, reviewer in zip(stores, ("Ana", "Ben"), strict=True):
        proposal_id = store.load("case-047").proposal.proposal_id
        assert store.approve("case-047", proposal_id, reviewer) == "posted"
    for store, reviewer in zip(stores, ("Ana", "Ben"), strict=True):
        reviewers = {entry.reviewer for entry in store.load("case-047").log if entry.reviewer}
        assert reviewers == {reviewer}


def test_a_copy_ends_after_24_hours(copies, database_url):
    copy_id = copies.start()
    _age(database_url, copy_id, "23 hours 59 minutes")
    assert len(copies.open(copy_id).summaries()) == 8
    _age(database_url, copy_id, "24 hours")
    with pytest.raises(NoCopy):
        copies.open(copy_id)
    assert _ids(database_url) == {copy_id}


def test_an_invented_id_opens_nothing(copies):
    copy_id = copies.start()
    # The real one must have a letter, or its capitals would be the same.
    while copy_id.isdigit():
        copy_id = copies.start()
    wrong = (None, "", INVENTED, "invoice_agent", 'x" --', copy_id.upper(), f"{copy_id}\n")
    for value in wrong:
        with pytest.raises(NoCopy):
            copies.open(value)


def test_an_id_that_cannot_be_real_is_refused_without_the_database():
    with pytest.raises(NoCopy):
        Copies(OFF).open('x" --')


def test_the_last_place_is_given_once(database_url):
    copies = Copies(database_url, limit=2)
    copies.create_tables()
    first = copies.start()
    results = _at_once(copies.start, copies.start)
    assert sorted(type(result).__name__ for result in results) == ["Busy", "str"]
    (second,) = [result for result in results if isinstance(result, str)]
    assert re.fullmatch("[0-9a-f]{32}", second)
    assert _ids(database_url) == {first, second}


def test_a_failed_start_leaves_nothing(copies, database_url, monkeypatch):
    def fail(store):
        store.create_tables()
        case = load_demo_cases()[0]
        store.save_proposal(case.records, PDF, case.result, case.method, case.model)
        raise RuntimeError("stopped halfway")

    monkeypatch.setattr(copies_module, "fill", fail)
    with pytest.raises(RuntimeError, match="stopped halfway"):
        copies.start()
    assert _ids(database_url) == set() and _schemas(database_url) == set()


def test_a_half_filled_copy_never_opens(copies, database_url):
    _run(database_url, "INSERT INTO demo.copies (copy_id) VALUES (%s)", (INVENTED,))
    with pytest.raises(NoCopy):
        copies.open(INVENTED)
    _age(database_url, INVENTED, "9 minutes")
    assert copies.remove_expired() == 0
    _age(database_url, INVENTED, "10 minutes")
    assert copies.remove_expired() == 1
    assert _ids(database_url) == set()


def test_start_again_replaces_the_old_copy(database_url):
    copies = Copies(database_url, limit=1)
    copies.create_tables()
    old = copies.start()
    with pytest.raises(Busy):
        copies.start()
    new = copies.start(replace=old)
    assert _ids(database_url) == {new} and _schemas(database_url) == {f"copy_{new}"}


def test_an_invented_id_replaces_nothing(copies, database_url):
    first = copies.start()
    second = copies.start(replace='x" --')
    assert _ids(database_url) == {first, second}


def test_expired_copies_are_removed(copies, database_url):
    live, *old = [copies.start() for _ in range(4)]
    for copy_id in old:
        _age(database_url, copy_id, "25 hours")
    assert copies.remove_expired(most=1) == 1
    removed = _at_once(copies.remove_expired, copies.remove_expired)
    assert sum(removed) == 2
    assert _ids(database_url) == {live} and _schemas(database_url) == {f"copy_{live}"}
    assert len(copies.open(live).summaries()) == 8


def test_an_expired_copy_gives_its_place_to_a_new_one(database_url):
    copies = Copies(database_url, limit=1)
    copies.create_tables()
    _age(database_url, copies.start(), "24 hours")
    new = copies.start()
    assert _ids(database_url) == {new}


def test_nothing_about_the_visitor_is_saved(copies, database_url):
    columns = _run(
        database_url,
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'demo'",
    )
    assert {name for (name,) in columns} == {"copy_id", "created_at", "ready"}


def test_the_table_can_be_created_twice_at_once(database_url):
    copies = Copies(database_url)
    assert _at_once(copies.create_tables, copies.create_tables) == [None, None]


def test_a_database_that_is_off_is_reported():
    with pytest.raises(DatabaseProblem):
        Copies(OFF).start()
