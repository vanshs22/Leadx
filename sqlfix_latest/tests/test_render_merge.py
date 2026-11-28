"""A prospect must never receive a raw merge tag, an empty greeting, or someone else's field."""
from app.integrations.prod.email_outreach import render_merge, unresolved_tags

LEAD = {"name": "Acme Roofing", "city": "Austin", "owner_name": "Dana Cole", "email": "d@acme.com", "website": "https://acme.com"}


def test_natural_aliases_resolve_to_the_same_value():
    assert render_merge("Hi {{company_name}} / {{business_name}} / {{company}}", LEAD) == "Hi Acme Roofing / Acme Roofing / Acme Roofing"
    assert render_merge("{{owner_name}} {{first_name}} {{owner}}", LEAD) == "Dana Cole Dana Dana Cole"


def test_unknown_tags_are_removed_not_sent():
    out = render_merge("Hello {{company_name}}, about {{nonsense}} in {{city}}", LEAD)
    assert "{{" not in out and "Acme Roofing" in out and "Austin" in out


def test_empty_owner_falls_back_to_a_plain_greeting():
    lead = {"name": "Acme Roofing", "city": "Austin"}
    assert render_merge("Hi {{owner}}, quick question.", lead) == "Hi there, quick question."
    assert render_merge("Hello {{first_name}}! Welcome.", lead) == "Hello there! Welcome."
    assert render_merge("Hi {{owner_first}},", lead) == "Hi there,"


def test_named_owner_greeting_is_untouched():
    assert render_merge("Hi {{first_name}},", LEAD) == "Hi Dana,"


def test_tags_the_renderer_cannot_parse_are_caught_by_the_send_guard():
    # "{{ lead.name }}" has a dot, which the placeholder pattern does not match, so it survives rendering
    leftover = render_merge("Hello {{ lead.name }}", LEAD)
    assert unresolved_tags(leftover) == ["{{ lead.name }}"]
    assert unresolved_tags("clean text") == []
