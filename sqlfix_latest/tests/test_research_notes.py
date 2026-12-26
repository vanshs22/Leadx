"""Tests for optional research notes helper."""
from app.integrations.prod.research_notes import attach_research_notes, build_research_notes


def test_build_notes_from_signals():
    lead = {"id": "1", "has_booking": False, "google_rating": 3.2, "review_count": 4, "website": None, "email": "a@b.com"}
    notes = build_research_notes(lead)
    assert "No online booking detected" in notes["notes"]
    assert any("Google rating" in n for n in notes["notes"])
    assert "No website on file" in notes["notes"]
    assert "Email present" in notes["notes"]


def test_attach_does_not_mutate_original():
    lead = {"id": "2", "name": "Test"}
    out = attach_research_notes(lead)
    assert "research_notes" in out
    assert "research_notes" not in lead
