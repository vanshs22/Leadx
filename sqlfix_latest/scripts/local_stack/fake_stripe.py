"""LOCAL TEST stand-in for the Stripe API calls LeadX makes (checkout + billing-portal sessions). Records requests; never talks to Stripe.
usage: fake_stripe.py <port>"""
import json, sys, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
LOG, CANCELLED = [], []
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/__log": return self._send(200, LOG)
        if self.path.split("/")[-1] in CANCELLED: return self._send(200, {"id": self.path.split("/")[-1], "object": "subscription", "status": "canceled"})
        self._send(404, {"error": {"message": "not modelled"}})
    def do_DELETE(self):
        sid = self.path.split("/")[-1]
        if sid in CANCELLED: return self._send(404, {"error": {"message": "No such subscription"}})
        CANCELLED.append(sid); self._send(200, {"id": sid, "object": "subscription", "status": "canceled"})
    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()); LOG.append({"path": self.path, "form": {k: v[0] for k, v in form.items()}, "auth": self.headers.get("Authorization", "")[:12]})
        if self.path == "/v1/checkout/sessions":
            sid = "cs_test_" + uuid.uuid4().hex[:12]; return self._send(200, {"id": sid, "object": "checkout.session", "url": f"https://checkout.stripe.test/c/pay/{sid}"})
        if self.path == "/v1/billing_portal/sessions":
            return self._send(200, {"id": "bps_test", "object": "billing_portal.session", "url": "https://billing.stripe.test/p/session/test"})
        if self.path.startswith("/v1/subscriptions/"):  # cancel at period end
            return self._send(200, {"id": self.path.rsplit("/", 1)[1], "object": "subscription", "status": "active"})
        self._send(404, {"error": {"message": "not modelled"}})
    def do_DELETE(self):
        LOG.append({"path": self.path, "form": {}, "method": "DELETE"})
        if self.path.startswith("/v1/subscriptions/"):  # cancel now
            return self._send(200, {"id": self.path.split("?")[0].rsplit("/", 1)[1], "object": "subscription", "status": "canceled"})
        self._send(404, {"error": {"message": "not modelled"}})
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
