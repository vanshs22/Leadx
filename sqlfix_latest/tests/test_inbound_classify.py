"""Machine mail must not be treated as a person's reply."""
import email

import pytest

from app.integrations.prod.inbound_classify import AUTO_REPLY, BOUNCE, HUMAN, classify_inbound, match_send, referenced_ids


def msg(raw: str):
    return email.message_from_string(raw)


def test_out_of_office_by_header():
    m = msg("From: Dana <dana@acme.com>\nSubject: Re: Quick question\nAuto-Submitted: auto-replied\n\nThanks for your note.")
    assert classify_inbound(m, "Thanks for your note.")["kind"] == AUTO_REPLY


def test_out_of_office_by_subject_and_body():
    assert classify_inbound(msg("From: a@b.com\nSubject: Out of Office: Quick question\n\nhi"), "hi")["kind"] == AUTO_REPLY
    assert classify_inbound(msg("From: a@b.com\nSubject: Re: Quick question\n\nx"), "I am currently out of the office until Monday.")["kind"] == AUTO_REPLY


def test_dsn_hard_bounce_names_the_failed_recipient():
    raw = ("From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\nSubject: Delivery Status Notification (Failure)\n"
           "X-Failed-Recipients: gone@acme.com\nContent-Type: multipart/report; report-type=delivery-status; boundary=b\n\n--b\n\n550 5.1.1 user unknown")
    r = classify_inbound(msg(raw), "550 5.1.1 The email account that you tried to reach does not exist.")
    assert r == {"kind": BOUNCE, "bounce_type": "hard", "failed_recipient": "gone@acme.com"}


def test_soft_bounce_is_not_hard():
    raw = "From: postmaster@acme.com\nSubject: Undeliverable: hello\n\nx"
    r = classify_inbound(msg(raw), "452 4.2.2 mailbox full, try again later. Final-Recipient: rfc822; full@acme.com")
    assert r["kind"] == BOUNCE and r["bounce_type"] == "soft" and r["failed_recipient"] == "full@acme.com"


@pytest.mark.parametrize("subject,body", [
    ("Re: Quick question", "Sounds interesting, can you call me Tuesday?"),
    ("Re: Roof leads", "Please remove me from your list."),
    ("Undeliverable pizza order", "Your order could not be delivered to the address."),   # human subject mentioning delivery
])
def test_real_replies_stay_human(subject, body):
    assert classify_inbound(msg(f"From: Dana <dana@acme.com>\nSubject: {subject}\n\n{body}"), body)["kind"] == HUMAN


def test_reply_threading_ids():
    m = msg("From: a@b.com\nIn-Reply-To: <abc123@email.amazonses.com>\nReferences: <old@x.com> <abc123@email.amazonses.com>\n\nhi")
    ids = referenced_ids(m)
    assert ids == ["abc123@email.amazonses.com", "old@x.com"]
    assert match_send("abc123", ids) and match_send("abc123@email.amazonses.com", ids)
    assert not match_send("zzz999", ids) and not match_send(None, ids)
