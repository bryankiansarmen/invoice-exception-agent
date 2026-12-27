import pytest

from invoice_agent.storage import write_dataset


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    """A seed 7 dataset on disk. Tests only read it, because writing one takes seconds."""
    root = tmp_path_factory.mktemp("shared") / "data"
    write_dataset(root, 7)
    return root
