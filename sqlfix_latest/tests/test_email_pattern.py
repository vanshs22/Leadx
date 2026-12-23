import pytest

from app.integrations.prod import verify, waterfall_providers as wp

LEAD = {"owner_name": "Jane Q Roe", "website": "https://www.acme.com"}


@pytest.mark.parametrize("colleague,expected", [
    ("jsmith@acme.com", "jroe@acme.com"), ("john@acme.com", "jane@acme.com"), ("john_smith@acme.com", "jane_roe@acme.com"),
    ("smith@acme.com", "roe@acme.com"), ("info@acme.com", "jane.roe@acme.com"), ("jsmith@other.com", "jane.roe@acme.com"),
])
async def test_guess_copies_how_the_company_writes_its_addresses(monkeypatch, colleague, expected):
    async def mx(_):
        return True
    monkeypatch.setattr(verify, "email_has_mx", mx)
    lead = {**LEAD, "raw_extraction": {"people": [{"name": "John Smith", "email": colleague}]}}
    got = await wp.email_pattern_guess(lead, "email")
    assert got["value"] == expected and got["confidence"] < 0.7  # still a guess until a mailbox check
