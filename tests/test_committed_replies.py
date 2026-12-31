from pathlib import Path

from invoice_agent.checking import NoRequests, run_prompt
from invoice_agent.llm import SavedReplies

REPLIES = Path(__file__).parent.parent / "replies"


def test_the_committed_replies_are_the_ones_that_one_prompt_uses(dataset):
    # Only development cases and attacks run, so a held-back case's reply would be left over.
    model = SavedReplies(NoRequests("gemini-3.5-flash-lite"), REPLIES)
    assert run_prompt(dataset, model).missing == ()
    assert {path.name for path in REPLIES.iterdir()} == model.used
