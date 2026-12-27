import json

import pytest
from fakes import FakeModel, says

from invoice_agent.llm import Message, ModelError, PacedModel, Request, SavedReplies

REQUEST = Request(
    system="Copy the invoice.",
    messages=(Message(role="user", text="Here it is.", pdf=b"%PDF\xff\xfe"),),
)


def test_the_same_request_is_sent_once(tmp_path):
    fake = FakeModel([says("hello")])
    for _ in range(2):  # a new wrapper each time, as in a new process
        assert SavedReplies(fake, tmp_path).generate(REQUEST) == says("hello")
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"system": "Something else."},
        {"thinking": "medium"},
        {"messages": (Message(role="user", text="Here it is.", pdf=b"%PDF\xff\xfd"),)},
    ],
)
def test_a_changed_request_is_sent_again(tmp_path, changes):
    fake = FakeModel([says("one"), says("two")])
    saved = SavedReplies(fake, tmp_path)
    saved.generate(REQUEST)
    assert saved.generate(REQUEST.model_copy(update=changes)).message.text == "two"


def test_another_model_does_not_get_this_models_replies(tmp_path):
    SavedReplies(FakeModel([says("one")]), tmp_path).generate(REQUEST)
    other = FakeModel([says("two")])
    other.name = "other"
    assert SavedReplies(other, tmp_path).generate(REQUEST).message.text == "two"


def test_a_damaged_reply_is_asked_for_again(tmp_path):
    fake = FakeModel([says("one"), says("two")])
    SavedReplies(fake, tmp_path).generate(REQUEST)
    (file,) = tmp_path.iterdir()
    file.write_text(file.read_text(encoding="utf-8")[:20], encoding="utf-8")
    for _ in range(2):
        assert SavedReplies(fake, tmp_path).generate(REQUEST).message.text == "two"


def test_a_failure_is_not_saved(tmp_path):
    fake = FakeModel([ModelError("No quota."), says("one")])
    saved = SavedReplies(fake, tmp_path / "replies")
    with pytest.raises(ModelError):
        saved.generate(REQUEST)
    assert saved.generate(REQUEST).message.text == "one"


def test_a_folder_that_cannot_be_used_is_explained(tmp_path):
    (tmp_path / "file").write_text("a file")
    with pytest.raises(ModelError, match="Could not save"):
        SavedReplies(FakeModel([says("one")]), tmp_path / "file").generate(REQUEST)


def test_a_reply_saved_before_times_were_kept_still_loads(tmp_path):
    fake = FakeModel([says("one")])
    SavedReplies(fake, tmp_path).generate(REQUEST)
    (file,) = tmp_path.iterdir()
    content = json.loads(file.read_text(encoding="utf-8"))
    del content["seconds"]
    file.write_text(json.dumps(content), encoding="utf-8")
    assert SavedReplies(fake, tmp_path).generate(REQUEST).seconds == 0
    assert len(fake.requests) == 1


class FakeClock:
    """Time that passes only when a test moves it, or when something sleeps."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def test_requests_are_spaced_out():
    clock = FakeClock()
    paced = PacedModel(FakeModel([says("a"), says("b"), says("c")]), 4.5, clock, clock.sleep)
    paced.generate(REQUEST)
    clock.now = 1.0
    paced.generate(REQUEST)
    assert clock.sleeps == [3.5]
    clock.now += 10
    assert paced.generate(REQUEST).message.text == "c"
    assert clock.sleeps == [3.5]


def test_a_saved_reply_does_not_wait(tmp_path):
    clock = FakeClock()
    paced = PacedModel(FakeModel([says("one")]), 4.5, clock, clock.sleep)
    saved = SavedReplies(paced, tmp_path)
    assert saved.generate(REQUEST) == saved.generate(REQUEST) == says("one")
    assert clock.sleeps == []
