"""A key alone switches a paid provider on; People Data Labs, FullEnrich and Google Places."""
import asyncio

import httpx

from app.integrations.prod import data_keys, egress, enrichment_mesh, paid_adapters

LEAD = {"name": "Oak Dental LLC", "website": "https://oakdental.com", "city": "Austin", "owner_name": "Jane Roe"}


def answer(monkeypatch, handler):
    asked = []

    def serve(request):
        asked.append(request)
        return handler(request)

    monkeypatch.setattr(egress, "client", lambda **k: httpx.AsyncClient(transport=httpx.MockTransport(serve), headers=k.get("headers")))
    monkeypatch.setattr(data_keys, "used", lambda provider: None)
    return asked


def test_a_key_alone_runs_a_provider(monkeypatch):
    monkeypatch.setenv("LOCAL_VALIDATION_MODE", "false")
    monkeypatch.setenv("PDL_API_KEY", "k")
    monkeypatch.setattr(data_keys, "note_error", lambda *a: None)
    answer(monkeypatch, lambda r: httpx.Response(200, json={"data": {"work_email": "jane@oakdental.com"}}))
    out = asyncio.run(enrichment_mesh.enrich_with_paid_connectors(dict(LEAD), ["email"]))
    assert out["providers_attempted"] == ["peopledatalabs"] and out["patch"]["email"] == "jane@oakdental.com"


def test_people_data_labs_no_match_is_empty_and_a_refusal_is_reported(monkeypatch):
    monkeypatch.setenv("PDL_API_KEY", "k")
    answer(monkeypatch, lambda r: httpx.Response(404))
    assert asyncio.run(paid_adapters.peopledatalabs(LEAD, ["email", "industry"])) == {}
    answer(monkeypatch, lambda r: httpx.Response(401))
    assert asyncio.run(paid_adapters.peopledatalabs(LEAD, ["email"])) == {"_error": "http_401"}


def test_fullenrich_waits_for_the_result_and_asks_only_for_what_is_wanted(monkeypatch):
    monkeypatch.setenv("FULLENRICH_API_KEY", "k")

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(paid_adapters.asyncio, "sleep", no_wait)
    replies = iter([httpx.Response(200, json={"enrichment_id": "j1"}), httpx.Response(400, json={"code": "error.enrichment.in_progress"}),
                    httpx.Response(200, json={"status": "FINISHED", "data": [{"contact_info": {"most_probable_work_email": {"email": "jane@oakdental.com"}}}]})])
    asked = answer(monkeypatch, lambda r: next(replies))
    assert asyncio.run(paid_adapters.fullenrich(LEAD, ["email"])) == {"email": "jane@oakdental.com"}
    assert b"contact.work_emails" in asked[0].content and b"contact.phones" not in asked[0].content
    assert asyncio.run(paid_adapters.fullenrich({"name": "x"}, ["email"])) == {}  # no person, no paid call


def test_google_places_only_takes_a_listing_with_the_same_name(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "k")
    other = {"displayName": {"text": "Pine Florist"}, "nationalPhoneNumber": "(512) 555-0100"}
    same = {"displayName": {"text": "Oak Dental"}, "nationalPhoneNumber": "(512) 555-0111", "websiteUri": "https://oakdental.com"}
    answer(monkeypatch, lambda r: httpx.Response(200, json={"places": [other, same]}))
    assert asyncio.run(paid_adapters.google_places(LEAD, ["phone"])) == {"phone": "(512) 555-0111"}


def test_a_customer_key_is_used_only_inside_their_lookup(monkeypatch):
    monkeypatch.setenv("PDL_API_KEY", "ours")
    with data_keys.customer_keys({"PDL_API_KEY": "theirs"}):
        assert data_keys.key("PDL_API_KEY") == "theirs"
        data_keys.used("peopledatalabs")  # their use is not counted on our key
    assert data_keys.key("PDL_API_KEY") == "ours"
