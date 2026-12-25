"""A local stand-in for Serper Maps: PLACES businesses, ten to a page, no network and no charge.
Point the app at it with SERPER_BASE_URL=http://127.0.0.1:<port> and any SERPER_API_KEY."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLACES = 25
CALLS: list[dict] = []


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        CALLS.append(body)
        start = (int(body.get("page") or 1) - 1) * 10
        places = [{"title": f"Maps Practice {n}", "placeId": f"place-{n}", "phoneNumber": f"(360) 555-{1000 + n}",
                   "address": f"{n} Pine St, Tacoma, WA 98402", "rating": 4.5} for n in range(start, min(start + 10, PLACES))]
        out = json.dumps({"organic": []} if self.path.startswith("/search") else {"places": places}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def serve() -> int:
    """Start on a free port in the background and return it."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]
