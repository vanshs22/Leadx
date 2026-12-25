"""LOCAL TEST stand-in for the NOWPayments calls LeadX makes. Keeps invoices and payments in memory; never talks to NOWPayments.
usage: fake_nowpayments.py <port>.  Tests change a payment with POST /__set {"payment_id": ..., "payment_status": ...}."""
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
INVOICES, PAYMENTS = {}, {}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        kind, rid = self.path.strip("/").split("/")[-2:]; found = (INVOICES if kind == "__invoice" else PAYMENTS).get(rid)
        if kind == "payment" and self.headers.get("x-api-key") != "np_test_local": return self._send(403, {})
        self._send(200, found) if found else self._send(404, {"code": "PAYMENT_NOT_FOUND"})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
        if self.path == "/__set": PAYMENTS.setdefault(str(body["payment_id"]), {}).update(body); return self._send(200, PAYMENTS[str(body["payment_id"])])
        if self.headers.get("x-api-key") != "np_test_local": return self._send(403, {})
        if self.path != "/v1/invoice": return self._send(404, {})
        rid = str(4500000000 + len(INVOICES)); INVOICES[rid] = {**body, "id": rid, "price_amount": str(body["price_amount"]), "invoice_url": f"https://nowpayments.test/payment/?iid={rid}"}; self._send(201, INVOICES[rid])
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
