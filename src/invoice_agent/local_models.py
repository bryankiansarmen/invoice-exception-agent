"""The two small models that search uses. This is the only file that knows about FastEmbed.

They run on this computer, and are downloaded the first time they are needed.
"""

from collections.abc import Callable
from functools import cached_property

from invoice_agent.search import SearchError

_EMBEDDER = "BAAI/bge-small-en-v1.5"
_RERANKER = "Xenova/ms-marco-MiniLM-L-6-v2"


class LocalEmbedder:
    def passages(self, texts: list[str]) -> list[list[float]]:
        return [vector.tolist() for vector in self._model.passage_embed(texts)]

    def query(self, text: str) -> list[float]:
        (vector,) = self._model.query_embed(text)
        return vector.tolist()

    @cached_property
    def _model(self):
        # Imported here, because it is slow and most commands do not need it.
        from fastembed import TextEmbedding

        return _load(TextEmbedding, _EMBEDDER)


class LocalReranker:
    def scores(self, query: str, texts: list[str]) -> list[float]:
        return list(self._model.rerank(query, texts))

    @cached_property
    def _model(self):
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        return _load(TextCrossEncoder, _RERANKER)


def _load[M](kind: Callable[[str], M], name: str) -> M:
    try:
        return kind(name)
    except Exception as error:  # A failed download has no error type of its own.
        raise SearchError(
            f"Could not load the search model {name}: {error}\n"
            "The first run downloads it, which needs an internet connection."
        ) from error
