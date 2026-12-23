from app.integrations.prod.field_extract import extract_all
from app.integrations.prod.utils import normalize_phone


def test_filler_numbers_and_fax_numbers_are_not_phones():
    assert normalize_phone("(999) 999-9999") is None and normalize_phone("(212) 456-7890") == "2124567890"
    found = extract_all("<p>Phone: (212) 456-7890</p><p>Fax: (212) 456-7891</p>")["phones"]
    assert [p["value"] for p in found] == ["+12124567890"]
