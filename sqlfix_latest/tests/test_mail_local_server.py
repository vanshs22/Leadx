"""A customer mailbox against a real SMTP server on this machine (STARTTLS, login), token refresh, and private mail left alone."""
import base64
import socket
import ssl
import subprocess
import threading
import time

import pytest

from app.integrations.prod import connectors, imap_inbound
from app.integrations.prod.email_outreach import send_via_smtp_sync


def _serve(listener, context, got):
    conn, _ = listener.accept()
    f = conn.makefile("rwb")
    say = lambda line: (f.write(line.encode() + b"\r\n"), f.flush())
    say("220 local")
    while line := f.readline().decode(errors="replace").strip():
        verb = line.split()[0].upper()
        if verb == "EHLO":
            say("250-local"), say("250-STARTTLS"), say("250 AUTH PLAIN")
        elif verb == "STARTTLS":
            say("220 go")
            conn = context.wrap_socket(conn, server_side=True)
            f = conn.makefile("rwb")
        elif verb == "AUTH":
            got["login"] = base64.b64decode(line.split()[2]).split(b"\0")[1:]
            say("235 ok")
        elif verb == "DATA":
            say("354 go")
            body = b""
            while (chunk := f.readline()) != b".\r\n":
                body += chunk
            got["message"] = body.decode()
            say("250 queued")
        elif verb == "QUIT":
            say("221 bye")
            break
        else:
            got.setdefault("commands", []).append(line)
            say("250 ok")
    conn.close()


def test_a_mailbox_sends_over_tls_and_checks_the_certificate(tmp_path, monkeypatch):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost", "-keyout", key, "-out", cert], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    def send():
        listener = socket.create_server(("127.0.0.1", 0))
        got: dict = {}
        threading.Thread(target=lambda: _quiet(_serve, listener, context, got), daemon=True).start()
        box = {"host": "localhost", "port": listener.getsockname()[1], "user": "me", "password": "pw", "from_email": "me@sender.test"}
        return send_via_smtp_sync("you@lead.test", "Hello", "<p>Hi</p>", box=box), got

    refused, got = send()  # nobody vouches for this certificate yet
    assert not refused["ok"] and "login" not in got
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    result, got = send()
    assert result["ok"] and got["login"] == [b"me", b"pw"]
    assert "Subject: Hello" in got["message"] and any("you@lead.test" in c for c in got["commands"])


def _quiet(fn, *args):
    try:
        fn(*args)
    except OSError:  # the client hung up on a bad certificate
        pass


def test_an_expired_token_is_refreshed_and_saved(monkeypatch, fake_supabase):
    for name, value in (("CLIENT_ID", "id"), ("CLIENT_SECRET", "s"), ("OAUTH_REDIRECT_URI", "https://x/cb")):
        monkeypatch.setenv(f"HUBSPOT_{name}", value)
    monkeypatch.setattr(connectors, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(connectors, "decrypt_config", lambda blob: dict(blob))
    monkeypatch.setattr(connectors, "encrypt_config", lambda cfg: cfg)
    reply = type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: {"access_token": "new", "expires_in": 1800}})()
    monkeypatch.setattr(connectors.httpx, "post", lambda *a, **k: reply)
    row = {"id": "1", "provider": "hubspot", "secret_ref": {"access_token": "old", "refresh_token": "r", "expires_at": 1}}
    fake_supabase.store["integration_connections"] = [dict(row)]
    cfg = connectors._config(row)
    assert (cfg["access_token"], cfg["refresh_token"]) == ("new", "r") and cfg["expires_at"] > time.time()
    assert fake_supabase.rows("integration_connections")[0]["secret_ref"]["access_token"] == "new"


@pytest.mark.asyncio
async def test_private_mail_in_a_customer_inbox_is_left_alone(monkeypatch, fake_supabase):
    monkeypatch.setattr(imap_inbound, "get_supabase", lambda: fake_supabase)
    fake_supabase.store["email_sends"] = [{"tenant_id": "t1", "to_email": "lead@biz.test", "provider_id": "<a@x>"}]
    handled, flags = [], []

    async def reply(raw, tenant_id):
        handled.append(raw)
        return {"ok": True}
    monkeypatch.setattr("app.integrations.prod.inbound_email.handle_reply", reply)
    mail = {b"1": b"From: friend@home.test\r\nSubject: dinner\r\n\r\nfriday?", b"2": b"From: lead@biz.test\r\nSubject: Re: hi\r\n\r\nyes"}

    class Imap:
        def select(self, *a): pass
        def search(self, _, *terms): return "OK", [b"1 2"]
        def fetch(self, num, _): return "OK", [(b"", mail[num])]
        def store(self, *a): flags.append(a)
        def logout(self): pass
    monkeypatch.setattr(imap_inbound, "_open", lambda box: Imap())
    stats = await imap_inbound._poll_one(50, None, {"imap_host": "h"}, "t1")
    assert (stats["replies"], stats["ignored"], len(handled), flags) == (1, 1, 1, [])
