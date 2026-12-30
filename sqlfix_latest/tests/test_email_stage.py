from datetime import date, datetime, timezone

from app.integrations.prod import send_policy, sequences
from app.integrations.prod.email_composer import check_body


def test_a_step_can_be_limited_to_matching_leads():
    assert sequences.step_applies(None, {})
    assert sequences.step_applies("no_website", {"website": None})
    assert not sequences.step_applies("no_website", {"website": "https://a.example"})
    assert sequences.step_applies("low_rating", {"google_rating": 3.5})
    assert not sequences.step_applies("low_rating", {"google_rating": None})
    assert sequences.step_applies("few_reviews", {"review_count": 3})


def test_a_subject_wins_only_after_a_fair_run_and_a_clear_lead():
    a, b = {"subject": "a", "sent": 60, "replied": 9}, {"subject": "b", "sent": 60, "replied": 3}
    assert sequences.pick_winner(a, b) == "a"
    assert sequences.pick_winner(b, a) == "a"
    assert sequences.pick_winner({**a, "sent": 40}, b) is None
    assert sequences.pick_winner(a, {**b, "replied": 8}) is None
    assert sequences.pick_winner(a, None) is None


def test_no_cold_mail_on_us_or_uk_holidays():
    ny, uk = "America/New_York", "Europe/London"
    assert send_policy.is_holiday(date(2026, 11, 26), ny)  # Thanksgiving
    assert send_policy.is_holiday(date(2026, 7, 3), ny)  # 4 July falls on a Saturday
    assert send_policy.is_holiday(date(2026, 4, 3), uk)  # Good Friday
    assert send_policy.is_holiday(date(2027, 12, 27), uk) and send_policy.is_holiday(date(2027, 12, 28), uk)
    assert not send_policy.is_holiday(date(2026, 11, 26), uk)
    lead = {"state": "NY", "country": "US"}
    christmas = datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)
    assert not send_policy.is_business_hours(lead, christmas)
    assert send_policy.next_business_window(lead, christmas).date() == date(2026, 12, 28)


def test_the_writing_check_names_machine_wording_but_not_merge_tags():
    plain = check_body("<p>Hi {{owner}}, I saw {{company}} in {{city}} has no online booking. Worth a call?</p>")
    assert not any("machine-written" in i["message"] for i in plain["issues"])
    stiff = check_body("<p>I hope this email finds you well. We leverage seamless tools.</p>")
    assert any("machine-written" in i["message"] for i in stiff["issues"])
