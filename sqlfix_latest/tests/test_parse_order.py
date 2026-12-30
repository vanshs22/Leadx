"""One line of plain words becomes the trade and place of a lead order."""
import pytest

from app.integrations.prod.nl_search import parse_order


@pytest.mark.parametrize("text,vertical,country,region,city,either", [
    ("new york hvac", "hvac", "US", "NY", "New York", True),
    ("HVAC New York state", "hvac", "US", "NY", "", False),
    ("plumbers in new york city", "plumbers", "US", "NY", "New York", False),
    ("roofers in Texas", "roofers", "US", "TX", "", False),
    ("austin tx plumbers", "plumbers", "US", "TX", "Austin", False),
    ("find 500 med spa leads in Miami, FL", "med spa", "US", "FL", "Miami", False),
    ("dentists in Leeds uk", "dentists", "GB", "", "Leeds", False),
    ("heating and cooling houston", "heating and cooling", "US", "", "Houston", False),
    ("pet groomers in austin", "pet groomers", "US", "", "Austin", False),
    ("hvac in la", "hvac", "US", "", "La", False),
    ("electricians", "electricians", "US", "", "", False),
])
def test_a_line_becomes_trade_and_place(text, vertical, country, region, city, either):
    got = parse_order(text)
    assert (got["vertical"], got["country"], got["region"], got["city"], got["either"]) == (vertical, country, region, city, either)


def test_a_postcode_is_reported_not_silently_dropped():
    assert parse_order("dentists 77002") == {"vertical": "dentists", "country": "US", "region": "", "city": "", "either": False, "zip": "77002"}
