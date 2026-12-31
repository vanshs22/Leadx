"""LOCAL TEST ADAPTER for LEADX_EMAIL_VALIDATOR_URL. Sends nothing: it only resolves MX records over DNS and
reports the address as 'valid' when the domain has an MX and the local part looks like a mailbox.
Stands in for the SMTP probe, which the sandbox cannot run (outbound port 25 blocked). Never use in production.
usage: test_email_validator.py <port>"""
import json, re, socket, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
try:
    import dns.resolver as R
except Exception:
    R = None

def has_mx(domain):
    """True, False, or None when this machine's DNS cannot answer: a failed lookup never makes an address dead."""
    try:
        if R: return bool(list(R.resolve(domain, "MX", lifetime=4)))
        return bool(socket.getaddrinfo(domain, 25))
    except Exception as exc:
        return False if type(exc).__name__ == "NXDOMAIN" else None


def verdict(email):
    ok = bool(re.fullmatch(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", email))
    mx = has_mx(email.rsplit("@", 1)[1]) if ok else False
    return {"status": "unknown" if mx is None else "valid" if mx else "invalid", "smtp_valid": mx, "mx_valid": mx, "test_adapter": True}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        e = (parse_qs(urlparse(self.path).query).get("email") or [""])[0].lower()
        body = json.dumps(verdict(e)).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
