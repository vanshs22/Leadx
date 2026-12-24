"""LOCAL TEST stand-in for the Razorpay calls LeadX makes. Keeps subscriptions and payment links in memory; never talks to Razorpay.
usage: fake_razorpay.py <port>.  Tests change a record with POST /__set {"id": ..., "status": ...}."""
import json, sys, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
DB = {}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _bad(self): self._send(400, {"error": {"code": "BAD_REQUEST_ERROR", "description": "not allowed"}})
    def do_GET(self):
        u = urlparse(self.path); part = u.path.split("/")
        if u.path == "/v1/invoices":
            sid = parse_qs(u.query).get("subscription_id", [""])[0]
            return self._send(200, {"items": [{"id": "inv_1", "invoice_number": None, "status": "paid", "amount": 1249900, "currency": "INR", "paid_at": int(time.time()), "short_url": "https://rzp.test/inv_1"}] if sid in DB else []})
        self._send(200, DB[part[-1]]) if part[-1] in DB else self._bad()
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}"); part = self.path.strip("/").split("/")
        if self.path == "/__set": DB.setdefault(body["id"], {}).update(body); return self._send(200, DB[body["id"]])
        if not self.headers.get("Authorization", "").startswith("Basic "): return self._send(401, {})
        if self.path == "/v1/subscriptions": rid = "sub_" + uuid.uuid4().hex[:14]
        elif self.path == "/v1/payment_links": rid = "plink_" + uuid.uuid4().hex[:14]
        elif part[-1] == "cancel" and part[2] in DB:
            sub = DB[part[2]]
            if sub["status"] in ("cancelled", "completed", "expired"): return self._bad()
            if not body.get("cancel_at_cycle_end"): sub["status"] = "cancelled"
            return self._send(200, sub)
        else: return self._bad()
        DB[rid] = {**body, "id": rid, "status": "created", "short_url": f"https://rzp.test/{rid}", "current_start": None, "current_end": None}; self._send(200, DB[rid])
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
