"""A stand-in Jellyfin on the loopback for the tests: /Sessions, and (when items are given)
the item, refresh and subtitle routes that player.py asks."""
import http.server
import json
import threading
from urllib.parse import parse_qs, urlsplit


class FakeJellyfin:
    def __init__(self):
        self.sessions = []          # the answer of /Sessions, or a function of the call number
        self.calls = 0              # /Sessions requests so far
        self.requests = []          # (method, path, headers)
        self.items = []             # [{"Id", "Path", "MediaStreams", "MediaSources"}]
        self.subtitle_text = lambda: ""
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, body, ctype="application/json"):
                b = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                url = urlsplit(self.path)
                outer.requests.append(("GET", url.path, dict(self.headers)))
                if url.path == "/Sessions":
                    outer.calls += 1
                    s = outer.sessions
                    self._send(s(outer.calls) if callable(s) else s)
                elif url.path == "/Items":
                    ids = parse_qs(url.query).get("ids")
                    self._send({"Items": [i for i in outer.items if not ids or i["Id"] in ids]})
                elif url.path.endswith("Stream.srt"):
                    self._send(outer.subtitle_text(), "text/plain")
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                outer.requests.append(("POST", urlsplit(self.path).path, dict(self.headers)))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def env(self):
        return {"JELLYFIN_URL": self.url, "JELLYFIN_API_KEY": "test-key", "PATH_MAP": "{}"}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def playing(path, device="TV", paused=False):
    return [{"Id": "s1", "DeviceName": device, "UserName": "someone",
             "NowPlayingItem": {"Path": str(path), "Id": "item1"}, "PlayState": {"IsPaused": paused}}]
