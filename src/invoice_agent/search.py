"""Contract search by keyword and meaning. The clauses of every case are stored in PostgreSQL."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal, Protocol

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector

from invoice_agent.base import Clause
from invoice_agent.database import explain
from invoice_agent.models import Contract

type Search = Callable[[str], list[Clause]]
Mode = Literal["keyword", "meaning", "merged", "reordered"]

_CANDIDATES = 20  # Taken from each of the two searches.
_REORDERED = 10
_RANK_OFFSET = 60  # The usual constant for merging ranked lists.
# Not part of a longer number, and not a percentage.
_CLAUSE_NUMBER = re.compile(
    r"(?<![\w.,])(a?\d+\.\d+)(?!\w|\.\d|\s*%|\s*per ?cent\b)", re.IGNORECASE
)

# In a schema of its own, because the database may belong to something else.
_CREATE = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS invoice_agent;
DROP TABLE IF EXISTS invoice_agent.clauses;
CREATE TABLE invoice_agent.clauses (
    case_id text,
    clause_id text,
    text text NOT NULL,
    embedding vector(384) NOT NULL,
    words tsvector GENERATED ALWAYS AS (to_tsvector('english', clause_id || ' ' || text)) STORED,
    PRIMARY KEY (case_id, clause_id)
);
"""
_INSERT = """
INSERT INTO invoice_agent.clauses (case_id, clause_id, text, embedding) VALUES (%s, %s, %s, %s)
"""
_DELETE = "DELETE FROM invoice_agent.clauses WHERE case_id = ANY(%s)"
_STORED = "SELECT clause_id, text FROM invoice_agent.clauses WHERE case_id = %s"
# One shared word is enough, so the words are joined with "or" instead of "and".
_KEYWORD = """
WITH wanted AS (
    SELECT replace(plainto_tsquery('english', %(query)s)::text, ' & ', ' | ')::tsquery AS query
)
SELECT clause_id FROM invoice_agent.clauses, wanted
WHERE case_id = %(case_id)s AND words @@ query
ORDER BY ts_rank_cd(words, query) DESC, clause_id
LIMIT %(limit)s
"""
# No vector index: a case has a few hundred clauses at most, and an exact scan never misses one.
_MEANING = """
SELECT clause_id FROM invoice_agent.clauses
WHERE case_id = %(case_id)s
ORDER BY embedding <=> %(vector)s, clause_id
LIMIT %(limit)s
"""


class SearchError(Exception):
    """The contract could not be searched. The message is written for the user."""


class Embedder(Protocol):
    """Turns text into 384 numbers. Texts that mean similar things get similar numbers."""

    def load(self) -> None:
        """Get the model ready, or raise a SearchError."""

    def passages(self, texts: list[str]) -> list[list[float]]: ...

    def query(self, text: str) -> list[float]: ...


class Reranker(Protocol):
    def load(self) -> None: ...

    def scores(self, query: str, texts: list[str]) -> list[float]: ...


class ClauseIndex:
    def __init__(self, url: str, embedder: Embedder, reranker: Reranker):
        self._url = url
        self._embedder = embedder
        self._reranker = reranker

    def build(self, contracts: dict[str, Contract]) -> int:
        """Replace everything that is stored, and return the number of clauses."""
        # Connects first, so that a database that is off is reported before the slow part.
        with self._connect():
            pass
        rows = self._rows(contracts)
        with self._connect() as connection:
            connection.execute(_CREATE)
            _insert(connection, rows)
        return len(rows)

    def add(self, contracts: dict[str, Contract]) -> None:
        """Replace only the clauses of these cases."""
        with self._connect() as connection:
            connection.execute(_STORED, ("",))  # Reports a missing index before the slow part.
        rows = self._rows(contracts)
        with self._connect() as connection:
            connection.execute(_DELETE, (list(contracts),))
            _insert(connection, rows)

    def _rows(self, contracts: dict[str, Contract]) -> list[tuple[str, str, str, Vector]]:
        clauses = [(case_id, c) for case_id, held in contracts.items() for c in held.clauses]
        self._load_models()
        texts = list(dict.fromkeys(clause.text for _, clause in clauses))
        vectors = dict(zip(texts, map(Vector, self._embedder.passages(texts)), strict=True))
        return [(case_id, c.clause_id, c.text, vectors[c.text]) for case_id, c in clauses]

    def for_case(self, case_id: str, contract: Contract) -> Search:
        with self._connect() as connection:
            stored = dict(connection.execute(_STORED, (case_id,)).fetchall())
        if stored != {clause.clause_id: clause.text for clause in contract.clauses}:
            raise _no_index()
        self._load_models()
        return lambda query: self.search(case_id, query)

    def _load_models(self) -> None:
        """Load both now, so that a missing one is noticed before the agent starts."""
        self._embedder.load()
        self._reranker.load()

    def search(
        self, case_id: str, query: str, mode: Mode = "reordered", limit: int = 5
    ) -> list[Clause]:
        # PostgreSQL text cannot hold a NUL, and a lone surrogate cannot be sent at all.
        query = query.replace("\0", " ").encode(errors="replace").decode().strip()
        if not query:
            return []
        lists = []
        vector = None if mode == "keyword" else Vector(self._embedder.query(query))
        values = {"case_id": case_id, "query": query, "limit": _CANDIDATES, "vector": vector}
        with self._connect() as connection:
            texts = dict(connection.execute(_STORED, (case_id,)).fetchall())
            if not texts:
                raise _no_index()
            register_vector(connection)
            if mode != "meaning":
                lists.append([row[0] for row in connection.execute(_KEYWORD, values)])
            if mode != "keyword":
                lists.append([row[0] for row in connection.execute(_MEANING, values)])

        first = _named(query, texts)
        rest = [clause_id for clause_id in _merge(lists) if clause_id not in first]
        if mode == "reordered" and rest:
            rest = self._reorder(query, rest[:_REORDERED], texts)
        return [Clause(clause_id=i, text=texts[i]) for i in (first + rest)[:limit]]

    def _reorder(self, query: str, clause_ids: list[str], texts: dict[str, str]) -> list[str]:
        scores = self._reranker.scores(query, [texts[i] for i in clause_ids])
        by_id = dict(zip(clause_ids, scores, strict=True))
        return sorted(clause_ids, key=by_id.__getitem__, reverse=True)

    @contextmanager
    def _connect(self) -> Iterator[psycopg.Connection]:
        """One transaction, with every failure explained."""
        try:
            with psycopg.connect(self._url, connect_timeout=3) as connection:
                yield connection
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn) as error:
            raise _no_index() from error
        except psycopg.Error as error:
            raise SearchError(explain(error)) from error


def _insert(connection: psycopg.Connection, rows: list[tuple[str, str, str, Vector]]) -> None:
    register_vector(connection)
    connection.cursor().executemany(_INSERT, rows)


def _no_index() -> SearchError:
    return SearchError(
        "The search index does not match the dataset. Run `invoice-agent index` to build it."
    )


def _merge(lists: list[list[str]]) -> list[str]:
    scores = {}
    for clause_ids in lists:
        for rank, clause_id in enumerate(clause_ids, start=1):
            scores[clause_id] = scores.get(clause_id, 0) + 1 / (_RANK_OFFSET + rank)
    return sorted(scores, key=lambda i: (-scores[i], i))


def _named(query: str, texts: dict[str, str]) -> list[str]:
    """The clauses whose number is in the query, and the clauses that name one of them."""
    wanted = _numbers(query) & texts.keys()
    named = [i for i, text in texts.items() if i in wanted or _numbers(text) & wanted]
    return sorted(named, key=_in_number_order)


def _numbers(text: str) -> set[str]:
    return {number.upper() for number in _CLAUSE_NUMBER.findall(text)}


def _in_number_order(clause_id: str) -> tuple:
    """Amendments come last, as they do in the contract."""
    section, part = clause_id.removeprefix("A").split(".")
    return clause_id.startswith("A"), int(section), int(part)
