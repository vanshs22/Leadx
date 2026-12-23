"""Second subject lines, the booking link tag, and the warning when two people edit custom fields."""
import pytest
from fastapi import HTTPException

from app.crm import crm_api
from app.integrations.prod import sequences
from app.integrations.prod.email_outreach import render_merge


def test_half_the_enrollments_get_the_second_subject():
    step = {"step_number": 1, "subject": "A", "subject_b": "B"}
    got = [sequences._variant(step, f"e{i}")["subject"] for i in range(400)]
    assert 150 < got.count("B") < 250
    assert sequences._variant(step, "e1") == sequences._variant(step, "e1")
    assert sequences._variant({"subject": "A"}, "e1")["subject"] == "A"


def test_results_are_counted_per_subject(fake_supabase):
    fake_supabase.store.update({
        "email_sequence_sends": [{"enrollment_id": f"e{i}", "step_number": 1, "subject": s, "status": "sent"} for i, s in enumerate("AAB")],
        "email_replies": [{"tenant_id": "t1", "assignment_id": "a2", "category": "positive"}],
    })
    stats = sequences.sequence_stats(fake_supabase, "t1", [{"id": f"e{i}", "assignment_id": f"a{i}"} for i in range(3)])
    assert [(x["subject"], x["sent"], x["replied"]) for x in stats["subjects"]] == [("A", 2, 0), ("B", 1, 1)]


def test_the_booking_link_tag():
    assert render_merge("Book: {{booking_link}}", {}, {"booking_link": "https://cal.com/x"}) == "Book: https://cal.com/x"


@pytest.mark.asyncio
async def test_saving_over_someone_elses_change_is_refused(monkeypatch, fake_supabase):
    monkeypatch.setattr(crm_api, "_sb", lambda: fake_supabase)

    async def quiet(*a, **k):
        return None
    monkeypatch.setattr(crm_api, "_log_activity", quiet)
    tid, aid = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    fake_supabase.store["lead_assignments"] = [{"id": aid, "tenant_id": tid, "lead_id": "l1", "custom_fields": {"size": "5"}}]
    ctx = type("C", (), {"user_id": "u"})()
    stale = crm_api.LeadUpdate(custom_fields={"size": "9"}, expected_custom_fields={})
    with pytest.raises(HTTPException) as err:
        await crm_api.update_lead(tid, aid, stale, ctx)
    assert err.value.status_code == 409
    await crm_api.update_lead(tid, aid, crm_api.LeadUpdate(custom_fields={"size": "9"}, expected_custom_fields={"size": "5"}), ctx)
    assert fake_supabase.rows("lead_assignments")[0]["custom_fields"] == {"size": "9"}
