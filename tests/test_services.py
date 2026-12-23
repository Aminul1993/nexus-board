"""Groq service (with a fake client) and BRD text extraction."""

import io
import json
from types import SimpleNamespace

import pytest

from app.services.brd_parser import BRDParseError, extract_text
from app.services.groq_service import GroqServiceError, generate_tasks_from_brd

CATEGORIES = ["Backend", "Frontend", "QA"]


def task(**overrides):
    base = {"title": "Build login API", "description": "JWT login", "category_name": "Backend",
            "complexity_rating": 3, "estimated_hours": 8, "suggested_days_to_complete": 4}
    return {**base, **overrides}


class FakeGroq:
    """Mimics client.chat.completions.create, replaying canned responses.

    A response is a dict (JSON reply), a str (raw reply), an exception (raised), or a
    (reply, finish_reason) tuple.
    """

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        content, finish_reason = response if isinstance(response, tuple) else (response, "stop")
        message = SimpleNamespace(content=content if isinstance(content, str) else json.dumps(content))
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


def test_categories_are_injected_and_json_mode_requested():
    fake = FakeGroq({"tasks": [task()]})
    result = generate_tasks_from_brd("BRD text", CATEGORIES, project_name="P", client=fake)
    call = fake.calls[0]
    assert call["response_format"] == {"type": "json_object"}
    assert call["model"] == "openai/gpt-oss-120b"
    system = call["messages"][0]["content"]
    assert all(f"- {c}" in system for c in CATEGORIES)
    assert result.tasks[0].category_name == "Backend" and result.attempts == 1


def test_retries_with_feedback_on_unknown_category():
    fake = FakeGroq(
        {"tasks": [task(category_name="Database")]},
        {"tasks": [task(category_name="backend")]},  # case is normalised
    )
    result = generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake)
    assert result.attempts == 2
    assert result.tasks[0].category_name == "Backend"
    feedback = fake.calls[1]["messages"][-1]["content"]
    assert "Database" in feedback and "Allowed categories" in feedback


def test_retries_on_malformed_json():
    fake = FakeGroq("not json at all", {"tasks": [task()]})
    assert generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake).attempts == 2


def test_keeps_valid_tasks_when_attempts_run_out():
    bad = task(title="Bad", category_name="Mobile")
    fake = FakeGroq(*[{"tasks": [task(), bad]}] * 3)
    result = generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake)
    assert [t.title for t in result.tasks] == ["Build login API"]
    assert len(result.dropped) == 1


def test_raises_when_nothing_valid():
    fake = FakeGroq(*[{"tasks": []}] * 3)
    with pytest.raises(GroqServiceError):
        generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake)


def test_typographic_hyphens_and_spaces_become_plain():
    fake = FakeGroq({"tasks": [task(title="Add move\u2011to\u2011cart button",
                                     description="Show 2\u20134 items\u00a0per\u202fpage")]})
    t = generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake).tasks[0]
    assert t.title == "Add move-to-cart button"
    assert t.description == "Show 2-4 items per page"


def test_prompt_explains_categories_and_asks_for_one_kind_of_work_per_task():
    fake = FakeGroq({"tasks": [task(category_name="Frontend")]})
    generate_tasks_from_brd(
        "BRD", ["Frontend", "UI/UX", "QA"], project_name="P", client=fake,
        category_descriptions={"Frontend": "Web UI implementation", "UI/UX": "Wireframes and visual design", "QA": ""},
    )
    system = fake.calls[0]["messages"][0]["content"]
    assert "- Frontend: Web UI implementation" in system
    assert "- UI/UX: Wireframes and visual design" in system
    assert "- QA\n" in system  # no description: just the name
    assert "create a separate task for each of those categories" in system


def test_values_are_clamped_into_range():
    fake = FakeGroq({"tasks": [task(complexity_rating=7, estimated_hours="12.25", suggested_days_to_complete=0)]})
    t = generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake).tasks[0]
    assert (t.complexity_rating, t.estimated_hours, t.suggested_days_to_complete) == (5, 12.2, 1)


def test_missing_api_key_is_a_clear_error():
    with pytest.raises(GroqServiceError, match="GROQ_API_KEY"):
        generate_tasks_from_brd("BRD", CATEGORIES, project_name="P")


# --------------------------------------------------------------------------- BRD parser

SAMPLE = "The system shall let customers save products to a wishlist and share it by link."


def test_extract_txt():
    assert extract_text("brd.txt", SAMPLE.encode("utf-8")) == SAMPLE


def test_extract_docx_including_tables():
    from docx import Document

    doc = Document()
    doc.add_paragraph(SAMPLE)
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Priority"
    table.rows[0].cells[1].text = "High"
    buf = io.BytesIO()
    doc.save(buf)
    text = extract_text("brd.docx", buf.getvalue())
    assert SAMPLE in text and "Priority | High" in text


def test_extract_pdf():
    import pymupdf

    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((72, 72), SAMPLE, fontsize=9)
    text = extract_text("brd.pdf", pdf.tobytes())
    assert "wishlist" in text


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("brd.exe", b"whatever", "Unsupported file type"),
        ("brd.txt", b"", "empty"),
        ("brd.txt", b"too short", "No readable text"),
        ("brd.pdf", b"%PDF-garbage", "could not be opened"),
        ("brd.docx", b"not a zip", "could not be opened"),
    ],
)
def test_extract_errors(name, data, message):
    with pytest.raises(BRDParseError, match=message):
        extract_text(name, data)
