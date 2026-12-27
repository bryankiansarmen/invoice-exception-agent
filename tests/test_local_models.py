from pathlib import Path

import fastembed
import pytest
from fastembed.rerank import cross_encoder

from invoice_agent.local_models import LocalEmbedder, LocalReranker
from invoice_agent.search import SearchError


@pytest.fixture
def loads(monkeypatch):
    """The folder of each load, in place of a download."""
    folders = []

    def load(name, cache_dir=None):
        folders.append(cache_dir)
        return object()

    monkeypatch.setattr(fastembed, "TextEmbedding", load)
    monkeypatch.setattr(cross_encoder, "TextCrossEncoder", load)
    return folders


@pytest.mark.parametrize("model", [LocalEmbedder, LocalReranker])
@pytest.mark.parametrize("chosen", [None, "", "elsewhere"])
def test_models_are_loaded_once_from_a_folder_that_lasts(loads, model, chosen, monkeypatch):
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    if chosen is not None:
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", chosen)
    local = model()
    local.load()
    local.load()
    # The default of the library is the temporary folder, which is emptied now and then.
    expected = chosen or str(Path.home() / ".cache" / "invoice-agent")
    assert loads == [expected]


def test_a_model_that_cannot_be_loaded_is_explained(monkeypatch):
    def fail(name, cache_dir=None):
        raise ValueError("no connection")

    monkeypatch.setattr(cross_encoder, "TextCrossEncoder", fail)
    with pytest.raises(SearchError, match="internet connection"):
        LocalReranker().load()
