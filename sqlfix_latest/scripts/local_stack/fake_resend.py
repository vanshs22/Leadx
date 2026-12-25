"""LOCAL TEST stand-in for Resend. Keeps every email in memory; never sends one.
usage: fake_resend.py <port>.  Tests read the mailbox of an address with GET /__inbox/<email> (newest first)."""
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote
SENT = []
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        to = unquote(self.path.rsplit("/", 1)[-1]).lower(); self._send(200, [m for m in reversed(SENT) if to in [t.lower() for t in m["to"]]])
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
        if self.headers.get("Authorization") != "Bearer re_local_fake": return self._send(401, {"name": "missing_api_key", "message": "Missing API key"})
        if self.path != "/emails" or not (body.get("from") and body.get("to") and body.get("subject")): return self._send(422, {"name": "missing_required_field"})
        SENT.append(body); self._send(200, {"id": f"re_{len(SENT)}"})
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
