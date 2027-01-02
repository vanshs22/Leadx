"""LOCAL TEST stand-in for Amazon SES (v2) and STS. Keeps every email in memory; never sends one.
usage: fake_ses.py <port>.  Tests read the mail of an address with GET /__inbox/<email> (newest first)."""
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote
SENT, TENANTS = [], set()
DKIM = {"Status": "SUCCESS", "Tokens": ["local1", "local2", "local3"]}
STS = ('<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/"><GetCallerIdentityResult>'
       '<Account>123456789012</Account><Arn>arn:aws:iam::123456789012:user/local</Arn><UserId>local</UserId>'
       '</GetCallerIdentityResult></GetCallerIdentityResponse>')
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, kind="application/json"):
        b = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path.startswith("/__inbox/"):
            to = unquote(self.path.rsplit("/", 1)[-1]).lower()
            return self._send(200, [m for m in reversed(SENT) if to in [t.lower() for t in m["Destination"]["ToAddresses"]]])
        if self.path == "/v2/email/account": return self._send(200, {"SendingEnabled": True, "ProductionAccessEnabled": True})
        if self.path.startswith("/v2/email/identities/"): return self._send(200, {"VerifiedForSendingStatus": True, "DkimAttributes": DKIM})
        self._send(404, {"message": "not found"})
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if b"Action=GetCallerIdentity" in raw: return self._send(200, STS, "text/xml")
        body = json.loads(raw or "{}")
        if self.path == "/v2/email/identities": return self._send(200, {"IdentityType": "DOMAIN", "VerifiedForSendingStatus": False, "DkimAttributes": DKIM})
        if self.path == "/v2/email/tenants": TENANTS.add(body["TenantName"]); return self._send(200, {"TenantName": body["TenantName"]})
        if self.path == "/v2/email/tenants/resources": return self._send(200, {})
        if self.path == "/v2/email/outbound-emails":
            if body.get("TenantName") and body["TenantName"] not in TENANTS: return self._send(400, {"message": "unknown tenant"})
            SENT.append(body); return self._send(200, {"MessageId": f"ses-local-{len(SENT)}"})
        self._send(404, {"message": "not found"})
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
