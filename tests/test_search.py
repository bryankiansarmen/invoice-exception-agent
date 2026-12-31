import time

import psycopg
import pytest
from fakes import FakeEmbedder, FakeReranker

from invoice_agent.base import Clause
from invoice_agent.models import Contract
from invoice_agent.search import ClauseIndex, SearchError

FREIGHT = "Freight is owed up to a cap."
NOTICES = "Notices are sent by email."
LAW = "The laws of the Philippines apply."


def _contract(*clauses):
    """A contract from (number, text) pairs."""
    return Contract(
        contract_id="CTR-01",
        supplier_id="SUP-01",
        clauses=tuple(Clause(clause_id=number, text=text) for number, text in clauses),
    )


def _index(url, *clauses, directions=None, scores=None):
    index = ClauseIndex(url, FakeEmbedder(directions), FakeReranker(scores))
    index.build({"case-001": _contract(*clauses)})
    return index


def _ids(clauses):
    return [clause.clause_id for clause in clauses]


def test_a_case_only_finds_its_own_clauses(database_url):
    index = ClauseIndex(database_url, FakeEmbedder(), FakeReranker())
    contracts = {
        "case-001": _contract(("6.3", FREIGHT)),
        "case-002": _contract(("6.3", "Freight is never owed.")),
    }
    assert index.build(contracts) == 2
    for case_id, contract in contracts.items():
        search = index.for_case(case_id, contract)
        assert search("freight") == list(contract.clauses)
        assert search("6.3") == list(contract.clauses)


def test_adding_a_contract_keeps_the_others(database_url):
    index = ClauseIndex(database_url, FakeEmbedder(), FakeReranker())
    old = _contract(("6.3", FREIGHT), ("7.1", LAW))
    index.build({"case-001": _contract(("6.3", FREIGHT)), "case-002": old})
    added = {"case-002": _contract(("6.3", "Freight is never owed.")), "case-003": old}
    index.add(added)
    for case_id, contract in {"case-001": _contract(("6.3", FREIGHT)), **added}.items():
        assert index.for_case(case_id, contract)("6.3")[0] == contract.clauses[0]
    with pytest.raises(SearchError):
        index.for_case("case-002", old)


def test_adding_without_an_index_is_explained(database_url):
    index = ClauseIndex(database_url, FakeEmbedder(), FakeReranker())
    with pytest.raises(SearchError, match="invoice-agent index"):
        index.add({"case-001": _contract(("6.3", FREIGHT))})


def test_a_clause_found_by_meaning_alone_is_returned(database_url):
    fillers = [(f"2.{n}", f"Freight notice {n}.") for n in range(1, 31)]
    index = _index(
        database_url,
        ("1.1", LAW),
        *fillers,
        directions={"legal system": 1, LAW: 1},
        scores={LAW: 1},
    )
    assert _ids(index.search("case-001", "legal system"))[0] == "1.1"
    assert index.search("case-001", "legal system", mode="keyword") == []


def test_a_clause_found_by_words_alone_is_returned(database_url):
    fillers = [(f"2.{n}", f"Notice number {n}.") for n in range(1, 31)]
    directions = {"arbitration": 1} | {text: 1 for _, text in fillers}
    index = _index(
        database_url,
        ("1.1", "Arbitration takes place in Makati."),
        *fillers,
        directions=directions,
        scores={"Arbitration takes place in Makati.": 1},
    )
    assert _ids(index.search("case-001", "arbitration"))[0] == "1.1"
    assert "1.1" not in _ids(index.search("case-001", "arbitration", mode="meaning", limit=20))


def test_any_shared_word_is_enough(database_url):
    index = _index(database_url, ("1.1", FREIGHT), ("1.2", NOTICES), ("1.3", LAW))
    found = index.search("case-001", "freight or notices", mode="keyword")
    assert set(_ids(found)) == {"1.1", "1.2"}


def test_a_clause_on_both_lists_comes_first_when_merged(database_url):
    index = _index(
        database_url,
        ("1.1", LAW),
        ("1.2", FREIGHT),
        ("1.3", NOTICES),
        directions={"freight": 1, FREIGHT: 1},
    )
    assert _ids(index.search("case-001", "freight", mode="merged"))[0] == "1.2"


def test_the_reranker_decides_the_order(database_url):
    clauses = (("1.1", FREIGHT), ("1.2", NOTICES), ("1.3", LAW))
    index = _index(database_url, *clauses, scores={LAW: 3, FREIGHT: 2, NOTICES: 1})
    assert _ids(index.search("case-001", "freight")) == ["1.3", "1.1", "1.2"]


def test_only_ten_clauses_are_reordered(database_url):
    reranker = FakeReranker()
    index = ClauseIndex(database_url, FakeEmbedder(), reranker)
    clauses = [(f"1.{n}", f"Freight rule {n}.") for n in range(1, 31)]
    index.build({"case-001": _contract(*clauses)})
    assert len(index.search("case-001", "freight")) == 5
    assert [len(texts) for texts in reranker.asked] == [10]


@pytest.mark.parametrize("query", ["6.3", "amendment to clause 6.3", "Clause 6.3."])
def test_a_clause_number_comes_first(database_url, query):
    named = "In clause 6.3, read PHP 5.00."
    others = (
        ("16.3", "Freight one."),
        ("6.30", "Freight two."),
        ("7.1", "A rise of 6.3% is allowed."),
        ("A1.1", "In clause 16.3, read PHP 6.00."),
    )
    index = _index(
        database_url,
        *others,
        ("A2.1", named),
        ("6.3", FREIGHT),
        scores={named: -2, FREIGHT: -1},
    )
    found = _ids(index.search("case-001", query, limit=6))
    assert found[:2] == ["6.3", "A2.1"]
    assert len(found) == len(set(found))


def test_a_percentage_is_not_a_clause_number(database_url):
    index = _index(database_url, ("6.3", FREIGHT), ("7.1", LAW), scores={LAW: 1})
    for query in ("a rise of 6.3%", "a rise of 6.3 percent"):
        assert _ids(index.search("case-001", query))[0] == "7.1"


def test_an_amendment_can_be_found_by_its_number(database_url):
    index = _index(database_url, ("7.1", LAW), ("A2.1", FREIGHT), scores={LAW: 1})
    assert _ids(index.search("case-001", "a2.1"))[0] == "A2.1"


@pytest.mark.parametrize(
    "query",
    ["'; DROP TABLE clauses; --", "&|!:*", "freight " * 625, "%s %(x)s", "a\x00b", "\ud800", "x\\"],
)
def test_odd_queries_are_safe(database_url, query):
    index = _index(database_url, ("1.1", FREIGHT))
    assert isinstance(index.search("case-001", query), list)
    assert index.search("case-001", "freight")


@pytest.mark.parametrize("query", ["", "  \n", "\x00"])
def test_an_empty_query_finds_nothing(database_url, query):
    assert _index(database_url, ("1.1", FREIGHT)).search("case-001", query) == []


def test_building_again_replaces_everything(database_url):
    index = _index(database_url, ("1.1", FREIGHT), ("1.2", LAW))
    contract = _contract(("1.1", NOTICES))
    assert index.build({"case-002": contract}) == 1
    assert index.for_case("case-002", contract)("notices") == list(contract.clauses)
    with pytest.raises(SearchError, match="invoice-agent index"):
        index.search("case-001", "freight")


def test_each_text_is_embedded_once(database_url):
    embedder = FakeEmbedder()
    index = ClauseIndex(database_url, embedder, FakeReranker())
    contract = _contract(("1.1", LAW), ("1.2", FREIGHT))
    assert index.build({"case-001": contract, "case-002": contract}) == 4
    assert sorted(embedder.embedded) == sorted([LAW, FREIGHT])


def test_a_failed_build_keeps_the_old_index(database_url):
    index = _index(database_url, ("1.1", FREIGHT))
    broken = _contract(("1.1", LAW), ("1.1", NOTICES))
    with pytest.raises(SearchError):
        index.build({"case-001": broken})
    assert _ids(index.search("case-001", "freight")) == ["1.1"]


def test_other_tables_are_left_alone(database_url):
    # DATABASE_URL may already name a database that belongs to something else.
    with psycopg.connect(database_url) as connection:
        connection.execute("CREATE TABLE clauses (note text)")
        connection.execute("INSERT INTO clauses VALUES ('mine')")
    _index(database_url, ("1.1", FREIGHT))
    with psycopg.connect(database_url) as connection:
        assert connection.execute("SELECT note FROM public.clauses").fetchall() == [("mine",)]


@pytest.mark.parametrize(
    "changed",
    [
        _contract(("1.1", LAW)),
        _contract(("1.2", FREIGHT)),
        _contract(("1.1", FREIGHT), ("1.2", LAW)),
    ],
)
def test_a_changed_contract_needs_a_new_index(database_url, changed):
    index = _index(database_url, ("1.1", FREIGHT))
    with pytest.raises(SearchError, match="invoice-agent index"):
        index.for_case("case-001", changed)


def test_an_empty_database_needs_an_index(database_url):
    index = ClauseIndex(database_url, FakeEmbedder(), FakeReranker())
    with pytest.raises(SearchError, match="invoice-agent index"):
        index.for_case("case-001", _contract(("1.1", FREIGHT)))
    with pytest.raises(SearchError, match="invoice-agent index"):
        index.search("case-001", "freight")


@pytest.mark.parametrize("url", ["postgresql://postgres:hidden@127.0.0.1:1/postgres", "nonsense"])
def test_a_database_that_is_off_is_explained(url):
    index = ClauseIndex(url, FakeEmbedder(), FakeReranker())
    started = time.monotonic()
    with pytest.raises(SearchError, match="docker compose up -d") as caught:
        index.for_case("case-001", _contract(("1.1", FREIGHT)))
    assert time.monotonic() - started < 5
    assert "hidden" not in str(caught.value)
