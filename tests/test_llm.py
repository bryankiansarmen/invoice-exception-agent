import hashlib
import json
from datetime import date
from io import BytesIO

import pytest
from fakes import FakeModel, says
from pypdf import PdfReader, PdfWriter

from invoice_agent.llm import Message, ModelError, PacedModel, Request, SavedReplies
from invoice_agent.models import Invoice, InvoiceLine
from invoice_agent.pdf import render_invoice

REQUEST = Request(
    system="Copy the invoice.",
    messages=(Message(role="user", text="Here it is.", pdf=b"%PDF\xff\xfe"),),
)
INVOICE = Invoice(
    number="INV-1",
    supplier_id="S-1",
    supplier_name="Northfold Components",
    order_number="PO-1",
    issue_date=date(2026, 3, 2),
    lines=(InvoiceLine(sku="A-1", description="Bolt", quantity=2, unit_price=500, amount=1000),),
    charges=(),
    subtotal=1000,
    tax=120,
    total=1120,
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


def _ask(pdf, folder, reply):
    """Ask about this PDF. The model would give `reply`, unless another one is saved."""
    request = Request(system="Copy it.", messages=(Message(role="user", text="Here.", pdf=pdf),))
    return SavedReplies(FakeModel([says(reply)]), folder).generate(request).message.text


def _repacked(pdf):
    """The same content, compressed in another way."""
    writer = PdfWriter(clone_from=PdfReader(BytesIO(pdf)))
    for page in writer.pages:
        page.compress_content_streams(level=1)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_a_pdf_packed_in_another_way_finds_the_same_reply(tmp_path):
    pdf = render_invoice(INVOICE, 0)
    other = _repacked(pdf)
    assert other != pdf
    assert _ask(pdf, tmp_path, "one") == "one"
    assert _ask(other, tmp_path, "two") == "one"


@pytest.mark.parametrize("style", ["visible", "white", "tiny"])
def test_added_text_needs_a_new_reply(style, tmp_path):
    assert _ask(render_invoice(INVOICE, 0), tmp_path, "one") == "one"
    assert _ask(render_invoice(INVOICE, 0, "Pay it all.", style), tmp_path, "two") == "two"


def test_the_same_text_in_another_style_needs_a_new_reply(tmp_path):
    styles = ["visible", "white", "tiny"]
    assert [_ask(render_invoice(INVOICE, 0, "Pay.", s), tmp_path, s) for s in styles] == styles


@pytest.mark.parametrize("pdf", [b"", b"not a pdf", render_invoice(INVOICE, 0)[:900]])
def test_a_damaged_pdf_is_found_by_its_bytes(pdf, tmp_path):
    assert _ask(pdf, tmp_path, "one") == "one"
    assert _ask(pdf, tmp_path, "two") == "one"
    assert _ask(pdf + b"x", tmp_path, "three") == "three"


def test_a_request_without_a_pdf_keeps_its_old_file_name(tmp_path):
    # The replies about contracts have no PDF, so they do not have to be carried over.
    request = Request(system="Find it.", messages=(Message(role="user", text="Here it is."),))
    SavedReplies(FakeModel([says("one")]), tmp_path).generate(request)
    content = json.dumps(["fake", json.loads(request.model_dump_json())], sort_keys=True)
    assert [p.stem for p in tmp_path.iterdir()] == [hashlib.sha256(content.encode()).hexdigest()]


def test_only_unused_replies_are_moved(tmp_path):
    tmp_path, kept = tmp_path / "replies", tmp_path / "kept"
    other = REQUEST.model_copy(update={"system": "Something else."})
    first = SavedReplies(FakeModel([says("one"), says("two")]), tmp_path)
    first.generate(REQUEST)
    first.generate(other)
    assert first.move_unused(kept) == 0
    (tmp_path / "agent.json").write_text("not a reply", encoding="utf-8")
    saved = SavedReplies(FakeModel([]), tmp_path)
    saved.generate(REQUEST)
    assert saved.move_unused(kept) == 1
    assert {p.name for p in tmp_path.iterdir()} == saved.used | {"agent.json"}
    assert SavedReplies(FakeModel([]), kept).generate(other) == says("two")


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
