#!/usr/bin/env python3
"""Local preview server for the static Legion game interface.

The original frontend expects the game's API to be present.  This server
provides a local preview account with every permission and serves the game
screens; API emulation and its in-memory state live in game.py.
"""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from contextlib import suppress
from threading import Lock, RLock
from time import time
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
from urllib.error import URLError
import json
import mimetypes
import os
import re
import secrets
import shutil

from websockets.datastructures import Headers
from websockets.frames import OP_BINARY, OP_CONT, OP_TEXT
from websockets.http11 import Request as WebSocketRequest
from websockets.protocol import OPEN
from websockets.server import ServerProtocol

from game import SPACE, Game


ORIGIN = "https://legiongame.gg"
BAKE_ORIGIN = "https://storage.yandexcloud.net/legion-next-bake/b/"
BAKE_PATH = "/next/b/"
CACHE_PATH = "/cache"
LIVE_PATH = "/api/live"
MAX_BODY = 65536
LOCAL_ORIGIN = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?")
CORS_HEADERS = {"accept", "authorization", "content-type", "x-requested-with"}
STATIC_SUFFIXES = (".js", ".css", ".json", ".webp", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff", ".woff2", ".ttf")
CACHE_DIR = Path(__file__).resolve().parent / ".preview-cache"
CACHE_LOCK = Lock()
CACHE_GENERATION = 0
CACHE_RESET_TOKEN = secrets.token_urlsafe(32)


def ttl_minutes(name, default):
    value = os.environ.get(name, str(default))
    if not re.fullmatch(r"[0-9]{1,9}", value):
        raise SystemExit(f"{name} must be a non-negative integer in minutes")
    return int(value)


def is_same_origin(origin, host):
    parsed_origin = urlparse(origin)
    if (parsed_origin.scheme not in {"http", "https"} or not parsed_origin.hostname
            or parsed_origin.username is not None or parsed_origin.password is not None
            or parsed_origin.path or parsed_origin.params or parsed_origin.query
            or parsed_origin.fragment):
        return False

    parsed_host = urlparse("//" + host)
    if (not parsed_host.hostname or parsed_host.username is not None
            or parsed_host.password is not None or parsed_host.path):
        return False

    try:
        default_port = 443 if parsed_origin.scheme == "https" else 80
        origin_port = parsed_origin.port or default_port
        host_port = parsed_host.port or default_port
    except ValueError:
        return False

    return (parsed_origin.hostname.rstrip(".").casefold(), origin_port) == (
        parsed_host.hostname.rstrip(".").casefold(), host_port
    )


ORIGIN_TTL_MINUTES = ttl_minutes("ORIGIN_TTL_MINUTES", 60)
BAKE_TTL_MINUTES = ttl_minutes("BAKE_TTL_MINUTES", 15)

def is_fresh(mtime, minutes, now):
    return minutes > 0 and mtime + minutes * 60 > now


def read_cached(path, minutes=None):
    with CACHE_LOCK:
        data = None
        with suppress(OSError):
            with path.open("rb") as cached:
                if minutes is None or is_fresh(os.fstat(cached.fileno()).st_mtime, minutes, time()):
                    data = cached.read()
        return data, CACHE_GENERATION


def store_cached(path, data, generation):
    pending = None
    with CACHE_LOCK:
        if generation != CACHE_GENERATION:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, delete=False) as target:
                pending = Path(target.name)
                target.write(data)
            pending.replace(path)
        except OSError:
            if pending is not None:
                with suppress(OSError):
                    pending.unlink()


def clear_cache():
    global CACHE_GENERATION
    with CACHE_LOCK:
        CACHE_GENERATION += 1
        if not CACHE_DIR.exists():
            return
        for entry in CACHE_DIR.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()


def cache_stats():
    groups = {
        False: {"name": "legiongame.gg", "ttl": ORIGIN_TTL_MINUTES, "fresh": 0, "expired": 0, "bytes": 0},
        True: {"name": "Yandex Cloud /b/", "ttl": BAKE_TTL_MINUTES, "fresh": 0, "expired": 0, "bytes": 0},
    }
    bake_dir = CACHE_DIR / BAKE_PATH.strip("/")
    with CACHE_LOCK:
        now = time()
        for directory, _, names in os.walk(CACHE_DIR):
            group = groups[Path(directory).is_relative_to(bake_dir)]
            for name in names:
                with suppress(OSError):
                    stat = (Path(directory) / name).stat()
                    status = "fresh" if is_fresh(stat.st_mtime, group["ttl"], now) else "expired"
                    group[status] += 1
                    group["bytes"] += stat.st_size
    return groups.values()


try:
    GAME = Game()
except (OSError, ValueError, KeyError) as error:
    raise SystemExit(f"Cannot load preview data: {error}") from error


class LiveConnection:
    """A live socket that accepts frames from its own thread and from others."""

    def __init__(self, protocol, wfile):
        self.protocol = protocol
        self.wfile = wfile
        self.lock = RLock()
        self.subscriptions = set()

    def flush(self):
        with self.lock:
            self.wfile.write(b"".join(self.protocol.data_to_send()))

    def send(self, event):
        with self.lock:
            if self.protocol.state is OPEN:
                self.protocol.send_text(json.dumps(event, ensure_ascii=False).encode())
                self.flush()


CONNECTIONS = set()
CONNECTIONS_LOCK = Lock()


def broadcast(frames):
    """Send (topic, frame) pairs; a None topic goes to every connection."""
    with CONNECTIONS_LOCK:
        connections = list(CONNECTIONS)
    for topic, frame in frames:
        for connection in connections:
            if topic is None or topic in connection.subscriptions:
                with suppress(OSError):
                    connection.send(frame)


GAME.deliver = broadcast


def api_path(path):
    """Every API route is also available under the /api/next prefix."""
    return "/api/" + path.removeprefix("/api/next/") if path.startswith("/api/next/") else path


class Handler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        print(f"{self.address_string()} - {format % args}")

    def end_headers(self):
        self.send_header("Vary", "Origin")
        origin = self.headers.get("Origin", "")
        if LOCAL_ORIGIN.fullmatch(origin) and urlparse(self.path).path != CACHE_PATH:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
        super().end_headers()

    def do_OPTIONS(self):
        method = self.headers.get("Access-Control-Request-Method")
        if method is not None:
            requested = self.headers.get("Access-Control-Request-Headers", "")
            headers = {name.strip().lower() for name in requested.split(",") if name.strip()}
            if (not LOCAL_ORIGIN.fullmatch(self.headers.get("Origin", ""))
                    or method not in {"GET", "HEAD", "POST", "OPTIONS"}
                    or not headers <= CORS_HEADERS):
                self.send_error(403)
                return
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", ", ".join(sorted(CORS_HEADERS)))
        self.send_header("Vary", "Access-Control-Request-Method, Access-Control-Request-Headers")
        self.end_headers()

    def send_body(self, raw):
        if self.command != "HEAD":
            self.wfile.write(raw)

    def send_json(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.send_body(raw)

    def send_html(self, raw):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.send_body(raw)

    def send_index(self):
        cache_path = CACHE_DIR / "index.html"
        raw, generation = read_cached(cache_path, ORIGIN_TTL_MINUTES)
        if raw is None:
            try:
                request = Request(ORIGIN + "/", headers={"User-Agent": "Legion local preview"})
                with urlopen(request, timeout=8) as upstream:
                    candidate = upstream.read()
                    if all(marker in candidate for marker in (b"<script", b"<html", b"legion-version")):
                        raw = candidate
                        if ORIGIN_TTL_MINUTES:
                            store_cached(cache_path, raw, generation)
            except (URLError, OSError):
                pass
        if raw is None:
            self.send_error(503, "Frontend unavailable and no fresh local copy exists")
            return
        self.send_html(raw)

    def serve_origin_static(self, path):
        if not path.startswith(BAKE_PATH) and not path.endswith(STATIC_SUFFIXES):
            return False

        if path.startswith(("/assets/", "/js/")):
            path = "/next/a/" + path.split("/", 2)[2]
        if (not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+", path)
                or path.rsplit("/", 1)[-1] in {".", ".."}):
            return False

        bake = path.startswith(BAKE_PATH)
        url = BAKE_ORIGIN + path.removeprefix(BAKE_PATH) if bake else ORIGIN + path
        cache_path = CACHE_DIR / path.lstrip("/")
        minutes = BAKE_TTL_MINUTES if bake else ORIGIN_TTL_MINUTES

        data, generation = read_cached(cache_path, minutes)
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if data is None:
            try:
                request = Request(url, headers={"User-Agent": "Legion local preview"})
                with urlopen(request, timeout=8) as upstream:
                    if upstream.status != 200 or upstream.headers.get_content_type() == "text/html":
                        return False
                    data = upstream.read()
                    content_type = upstream.headers.get("Content-Type", content_type)
                if minutes:
                    store_cached(cache_path, data, generation)
            except (URLError, OSError):
                return False

        if path.endswith(".js"):
            data = data.replace(BAKE_ORIGIN.encode(), BAKE_PATH.encode())
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.send_body(data)
        return True

    def send_cache_page(self, cleared):
        rows = "".join(
            "<tr>"
            f"<th scope='row'>{group['name']}</th><td>{group['ttl']} мин</td>"
            f"<td>{group['fresh']}</td><td>{group['expired']}</td>"
            f"<td>{group['bytes'] / 1024:.1f} КиБ</td>"
            "</tr>"
            for group in cache_stats()
        )
        status = '<p role="status">Кеш очищен.</p>' if cleared else ""
        self.send_html(f"""<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Кеш Legion Preview</title>
<style>
body {{ font: 1rem/1.5 system-ui, sans-serif; max-width: 48rem; margin: 3rem auto; padding: 0 1rem; }}
.table {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; text-align: left; }}
th, td {{ padding: .65rem; border-bottom: 1px solid #888; white-space: nowrap; }}
form {{ margin-top: 1.5rem; }}
button {{ font: inherit; padding: .45rem .8rem; cursor: pointer; }}
</style>
<main>
  <h1>Кеш Legion Preview</h1>
  {status}
  <div class="table">
    <table>
      <thead><tr><th scope="col">Источник</th><th scope="col">Срок</th><th scope="col">Актуальные</th><th scope="col">Просроченные</th><th scope="col">Объём</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>
  <form method="post" action="{CACHE_PATH}">
    <input type="hidden" name="token" value="{CACHE_RESET_TOKEN}">
    <button type="submit">Очистить весь кеш</button>
  </form>
</main>
</html>""".encode())

    def reset_cache(self):
        size = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,3}", size) or not 0 < int(size) <= 256:
            self.send_error(400)
            return
        expected = ("token=" + CACHE_RESET_TOKEN).encode()
        if not secrets.compare_digest(self.rfile.read(int(size)), expected):
            self.send_error(403)
            return
        try:
            clear_cache()
        except OSError as exc:
            self.log_error("Cache reset failed: %s", exc)
            self.send_error(500, "Cache reset failed")
            return
        self.send_response(303)
        self.send_header("Location", CACHE_PATH + "?cleared=1")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def read_body(self):
        """The request body as a JSON object, or None when it is too large."""
        size = self.headers.get("Content-Length", "0")
        if not re.fullmatch(r"[0-9]{1,6}", size) or int(size) > MAX_BODY:
            return None
        try:
            body = json.loads(self.rfile.read(int(size)) or b"{}")
        except (ValueError, RecursionError):
            return {}
        return body if isinstance(body, dict) else {}

    def do_POST(self):
        path = urlparse(self.path).path
        if path == CACHE_PATH:
            self.reset_cache()
            return
        body = self.read_body()
        if body is None:
            self.send_error(413)
            return
        path = api_path(path)
        if path == "/api/cmd":
            args = body.get("args", body)
            status, payload = GAME.command(body.get("cmd"), args, body.get("req"))
        else:
            status, payload = GAME.post(path, body)
        self.send_json(payload, status)
        GAME.flush()

    def serve_live(self):
        if self.command != "GET" or not self.headers.get("Upgrade"):
            self.send_response(426)
            self.send_header("Upgrade", "websocket")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.request_version != "HTTP/1.1":
            self.send_error(400)
            return

        origin = self.headers.get("Origin")
        if origin is not None and not is_same_origin(origin, self.headers.get("Host", "")):
            self.send_error(403, "WebSocket origin does not match request host")
            return

        protocol = ServerProtocol(origins=[origin, None], max_size=65536)
        request = WebSocketRequest(self.path, Headers(self.headers.raw_items()))
        # Feed the HTTP request already read by BaseHTTPRequestHandler before frames.
        protocol.receive_data(request.serialize())
        protocol.events_received()
        handshake = protocol.accept(request)
        protocol.send_response(handshake)
        self.close_connection = True
        self.log_request(handshake.status_code)
        connection = None
        try:
            self.wfile.write(b"".join(protocol.data_to_send()))
            if handshake.status_code != HTTPStatus.SWITCHING_PROTOCOLS:
                return

            connection = LiveConnection(protocol, self.wfile)
            connection.send(GAME.service_frame())
            with CONNECTIONS_LOCK:
                CONNECTIONS.add(connection)
            message = bytearray()
            message_type = None
            while protocol.state is OPEN:
                data = self.rfile.read1(65536)
                if not data:
                    break
                with connection.lock:
                    protocol.receive_data(data)
                    frames = protocol.events_received()
                    connection.flush()
                for frame in frames:
                    if frame.opcode in (OP_TEXT, OP_BINARY):
                        message_type = frame.opcode
                        message.clear()
                    if frame.opcode not in (OP_TEXT, OP_CONT) or message_type != OP_TEXT:
                        continue
                    message.extend(frame.data)
                    if frame.fin and protocol.state is OPEN:
                        try:
                            payload = json.loads(message.decode())
                        except (ValueError, RecursionError):
                            continue
                        for reply in GAME.live(payload, connection.subscriptions):
                            connection.send(reply)
                        GAME.flush()
        except OSError:
            pass
        finally:
            if connection is not None:
                with CONNECTIONS_LOCK:
                    CONNECTIONS.discard(connection)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == CACHE_PATH:
            self.send_cache_page(parse_qs(parsed.query).get("cleared") == ["1"])
            return
        if path in {LIVE_PATH, "/api/next/live"}:
            self.serve_live()
            return
        path = api_path(path)
        if path == "/api/world/main":
            world = {
                "world": {"id": "main", "map": "m1", "season": 1, "mode": "offline", "params": {}},
                "rev": 1,
                "owners": {},
                "space": SPACE,
                "phase": "season",
                "startedAt": 1797032934731,
                "planEnd": None,
                "closed": [],
            }
            etag = '"main-1-1"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw = json.dumps(world, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("ETag", etag)
            self.end_headers()
            self.send_body(raw)
            return

        if path.startswith("/api/"):
            status, payload = GAME.get(path, parse_qs(parsed.query))
            self.send_json(payload, status)
            return

        # Relative asset URLs on a direct channel load resolve below
        # `/c/<channel>/`. Strip that route prefix before static serving.
        channel_asset = re.match(r"^/c/([a-z0-9_]{1,25})/(.+)$", path, re.IGNORECASE)
        if channel_asset:
            path = "/" + channel_asset.group(2)

        if self.serve_origin_static(path):
            return

        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if path.startswith(BAKE_PATH) or path.endswith(STATIC_SUFFIXES):
            self.send_error(503, "Original static resource is unavailable")
            return

        # Client-side routes are handled by the embedded application shell.
        if (path in {"/", "/map", "/news"}
                or re.match(r"^/c/[a-z0-9_]{1,25}(?:/map)?/?$", path, re.IGNORECASE)):
            self.send_index()
            return

        self.send_error(404)

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "4173"))
    print(f"Legion preview: http://127.0.0.1:{port}/c/legion/")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
