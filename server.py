#!/usr/bin/env python3
"""Local preview server for the static Legion game interface.

The original frontend expects the game's API to be present.  This server
provides a small read-only preview account and enough API responses to open
the protected game screens locally.
"""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from contextlib import suppress
from threading import Lock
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


ORIGIN = "https://legiongame.gg"
BAKE_ORIGIN = "https://storage.yandexcloud.net/legion-next-bake/b/"
BAKE_PATH = "/next/b/"
CACHE_PATH = "/cache"
LIVE_PATH = "/api/live"
LOCAL_ORIGIN = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?")
CORS_HEADERS = {"accept", "authorization", "content-type", "x-requested-with"}
STATIC_SUFFIXES = (".js", ".css", ".json", ".webp", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff", ".woff2", ".ttf")
CACHE_DIR = Path(__file__).resolve().parent / ".preview-cache"
DATA_FILE = Path(__file__).resolve().parent / "preview-data.json"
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

# The town day/night cycle of the client: 100 minutes counted from the Unix epoch
# (dawn 10, day 50, evening 10, night 30). Values are the middle of each part.
DAY_CYCLE_MS = 100 * 60_000
DAY_PARTS_MS = {name: minute * 60_000 for name, minute in
                {"dawn": 5, "day": 35, "eve": 65, "night": 85}.items()}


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
    with DATA_FILE.open(encoding="utf-8") as data_file:
        PREVIEW_DATA = json.load(data_file)
except (OSError, ValueError) as error:
    raise SystemExit(f"Cannot load {DATA_FILE}: {error}") from error

BAG = PREVIEW_DATA["bag"]
BAG["used"] = sum(item["place"] == "bag" for item in BAG["items"])
ITEMS = {str(item["id"]): item for item in BAG["items"]}
HERO = {
    **PREVIEW_DATA["hero"],
    "bagUsed": BAG["used"],
    "bagSize": BAG["size"],
    "gear": {
        item["slot"]: {field: item[field] for field in ("id", "item", "enh")}
        for item in BAG["items"] if item["place"] == "worn"
    },
}
HERO_SUMMARY = {field: HERO[field] for field in ("key", "nick", "cls", "level", "power")}
MEMBERS = [
    {
        "hero": HERO["key"],
        **{field: HERO[field] for field in ("nick", "cls", "level", "power")},
        **PREVIEW_DATA["guildMembership"],
    },
    *PREVIEW_DATA["members"],
]
GUILD = {**PREVIEW_DATA["guild"], "members": len(MEMBERS), "leader": HERO["nick"]}
HOME_CHANNEL = PREVIEW_DATA["homeChannel"]
CHANNELS = {
    login: {"login": login, "style": login, **channel}
    for login, channel in PREVIEW_DATA["channels"].items()
}
POST = PREVIEW_DATA["post"]

for login, channel in CHANNELS.items():
    if channel.get("daytime") not in {None, *DAY_PARTS_MS}:
        raise SystemExit(f"Channel {login}: daytime must be one of {', '.join(DAY_PARTS_MS)}")

PLAYERS = {
    member["hero"]: {
        "key": member["hero"],
        **{field: member[field] for field in ("nick", "cls", "level", "power")},
    }
    for member in MEMBERS
}


def arena_team(keys):
    return [
        {
            **PLAYERS[key],
            "lead": index == 0,
            "style": HOME_CHANNEL,
            "card": {"power": PLAYERS[key]["power"]},
            "gear": HERO["gear"] if key == HERO["key"] else {},
        }
        for index, key in enumerate(keys)
    ]


SQUAD_DATA = PREVIEW_DATA["squad"]
SQUAD_MEMBERS = arena_team(SQUAD_DATA["members"])
SQUAD = {
    "id": SQUAD_DATA["id"], "tag": SQUAD_DATA["tag"], "lead": SQUAD_MEMBERS[0]["key"],
    "members": SQUAD_MEMBERS, "power": sum(member["power"] for member in SQUAD_MEMBERS),
    "full": len(SQUAD_MEMBERS) >= 5,
}
ARENA = PREVIEW_DATA["arena"]
ARENA_OFFERS = []
for offer in ARENA["offers"]:
    team = arena_team(offer["def"])
    ARENA_OFFERS.append({
        **offer, "def": team, "lead": team[0]["nick"],
        "power": sum(member["power"] for member in team),
    })

CHAT_ROOMS = PREVIEW_DATA["chatRooms"]


def response(data):
    return {"ok": True, "data": data}


def town_now(login):
    """Server time for the town clock, shifted to the channel's time of day."""
    now = int(time() * 1000)
    part = CHANNELS.get(login, {}).get("daytime") if isinstance(login, str) else None
    if part is None:
        return now
    return now - now % DAY_CYCLE_MS + DAY_PARTS_MS[part]


def live_reply(message):
    if not isinstance(message, dict):
        return None
    kind = message.get("t")
    room = message.get("room")
    # An empty town frame: no other heroes, only the clock. Districts and the
    # mine send the same request with "place" and are not emulated.
    if kind == "town" and "place" not in message:
        return {"k": "tf", "d": [], "me": HERO["key"], "now": town_now(message.get("ch"))}
    if kind == "chat":
        return {
            "k": "ci",
            "me": {"acc": HERO["key"], "nick": HERO["nick"], "lvl": HERO["level"]},
            "rooms": CHAT_ROOMS,
        }
    if kind in ("copen", "cmore") and any(chat_room["id"] == room for chat_room in CHAT_ROOMS):
        return {"k": "cf" if kind == "copen" else "cp", "room": room, "msgs": [], "more": False}
    if kind == "csay":
        return {"k": "cno", "req": message.get("req"), "error": "Чат в превью доступен только для чтения"}
    return None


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

    def do_POST(self):
        if urlparse(self.path).path == CACHE_PATH:
            self.reset_cache()
            return
        path = urlparse(self.path).path
        if path in {"/api/auth/logout", "/api/next/auth/logout"}:
            self.send_json({"ok": True})
            return
        if path.startswith(("/api/play/", "/api/next/play/")):
            self.send_json({"ok": True})
            return
        if path in {"/api/cmd", "/api/next/cmd"}:
            self.send_json({"ok": True, "data": {}})
            return
        if path in {"/api/err", "/api/next/err"}:
            self.send_json({"ok": True})
            return
        self.send_json({"ok": True})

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
        try:
            self.wfile.write(b"".join(protocol.data_to_send()))
            if handshake.status_code != HTTPStatus.SWITCHING_PROTOCOLS:
                return

            def send_event(event):
                protocol.send_text(json.dumps(event, ensure_ascii=False).encode())

            send_event({"k": "svc", "pause": {"on": False, "now": int(time() * 1000)}})
            self.wfile.write(b"".join(protocol.data_to_send()))
            message = bytearray()
            message_type = None
            while protocol.state is OPEN:
                data = self.rfile.read1(65536)
                if not data:
                    break
                protocol.receive_data(data)
                for frame in protocol.events_received():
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
                        reply = live_reply(payload)
                        if reply is not None:
                            send_event(reply)
                self.wfile.write(b"".join(protocol.data_to_send()))
        except OSError:
            pass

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
        query = parse_qs(parsed.query)

        # The current client uses the unprefixed API routes. Keep the legacy
        # routes available while sharing their fixture-backed implementations.
        aliases = {
            "/api/w/hero/view": "/api/next/w/hero/view",
            "/api/w/hero/bag": "/api/next/w/hero/bag",
            "/api/w/hero/info": "/api/next/w/hero/info",
            "/api/w/hero/skills": "/api/next/w/hero/skills",
            "/api/w/hero/store": "/api/next/w/hero/store",
            "/api/hero/journal": "/api/next/hero/journal",
            "/api/post/count": "/api/next/post/count",
            "/api/post": "/api/next/post",
            "/api/guild": "/api/next/guild",
            "/api/guild/members": "/api/next/guild/members",
            "/api/guild/requests": "/api/next/guild/requests",
            "/api/guild/log": "/api/next/guild/log",
            "/api/guilds": "/api/next/guilds",
            "/api/arena": "/api/next/arena",
            "/api/arena/invite": "/api/next/arena/invite",
            "/api/arena/week": "/api/next/arena/week",
            "/api/arena/log": "/api/next/arena/log",
        }
        path = aliases.get(path, path)

        if path == "/api/me":
            channels = [{"login": login, "displayName": channel["displayName"]}
                        for login, channel in CHANNELS.items()]
            self.send_json({
                **PREVIEW_DATA["account"], "mine": channels,
                "last": {"login": HOME_CHANNEL, "displayName": CHANNELS[HOME_CHANNEL]["displayName"]},
            })
            return

        if path.startswith("/api/channels/") or path.startswith("/api/next/channels/"):
            channel = CHANNELS.get(path.rsplit("/", 1)[-1])
            if channel is None:
                self.send_json({}, 404)
                return
            self.send_json({"channel": channel})
            return

        if path == "/api/top-channels" or path == "/api/next/top-channels":
            self.send_json({"channels": list(CHANNELS.values())})
            return
        if path in {"/api/channels", "/api/next/channels"}:
            channels = [
                {"login": login, "displayName": channel["displayName"],
                 "style": channel["style"], "heroes": channel.get("heroes", 0)}
                for login, channel in CHANNELS.items()
                if not query.get("q") or query["q"][0].casefold() in login.casefold()
            ]
            self.send_json(response({"channels": channels, "next": None}))
            return

        if path == "/api/next/w/hero/view":
            self.send_json(response(HERO))
            return
        if path == "/api/next/w/hero/bag":
            self.send_json(response(BAG))
            return
        if path == "/api/next/w/hero/info":
            item = ITEMS.get(query.get("id", [""])[0])
            if item is None:
                self.send_json({"ok": False, "error": "Предмет не найден"}, 400)
            else:
                self.send_json(response({"item": item}))
            return
        if path == "/api/next/post/count":
            unread = sum(POST["unread"].values())
            self.send_json(response({"unread": unread, "level": HERO["level"]}))
            return
        if path == "/api/next/post":
            self.send_json(response(POST))
            return
        if path == "/api/next/hero/journal":
            self.send_json(response({"rows": [], "more": False, "next": None}))
            return
        if path == "/api/next/w/hero/skills":
            self.send_json(response({
                "cls": HERO["cls"], "heroCls": HERO["cls"], "level": HERO["level"],
                "points": 1, "free": 0, "steps": {}, "eq": {"ab": None, "ult": None},
                "sets": [None, None, None], "si": 0,
                "tokens": {"n": 0, "got": 0, "cap": 130}, "reset": 0,
            }))
            return
        if path == "/api/next/w/hero/store":
            self.send_json(response({"size": 30, "buys": 0, "coins": HERO["coins"],
                                     "items": [], "ores": []}))
            return
        if path == "/api/hero/ach":
            self.send_json(response({"got": {}, "level": HERO["level"], "rar": 0,
                                     "inGuild": True, "arenaWins": ARENA["me"]["today"]["wins"],
                                     "title": None, "seenAt": 0, "pins": [], "own": []}))
            return
        if path == "/api/group":
            self.send_json(response({
                "g": SQUAD["id"], "me": HERO["key"], "lead": SQUAD["lead"],
                "members": [
                    {"hero": member["key"], "nick": member["nick"], "level": member["level"],
                     "cls": member["cls"], "look": None, "here": True}
                    for member in SQUAD_MEMBERS
                ],
                "pl": None, "mv": 0, "inv": [],
            }))
            return

        if path == "/api/next/guild":
            self.send_json(response({"hero": HERO["key"], "level": HERO["level"], "guild": GUILD,
                                     "role": MEMBERS[0]["role"], "invites": [], "applied": [],
                                     "rejoinAt": None, "createAt": None, "tasks": []}))
            return
        if path == "/api/next/guild/members":
            self.send_json(response({"guild": GUILD, "members": MEMBERS}))
            return
        if path == "/api/next/guild/requests":
            self.send_json(response({"list": []}))
            return
        if path == "/api/next/guilds":
            self.send_json(response({"guilds": [GUILD, *PREVIEW_DATA["otherGuilds"]], "more": False}))
            return
        if path == "/api/next/guild/log":
            self.send_json(response(PREVIEW_DATA["guildLog"]))
            return
        if path == "/api/next/arena":
            me = {**ARENA["me"], **HERO_SUMMARY, "cls": HERO["cls"],
                  "hero": True, "squad": SQUAD}
            self.send_json(response({**ARENA, "me": me, "offers": ARENA_OFFERS}))
            return
        if path == "/api/next/arena/week":
            self.send_json(response(ARENA["week"]))
            return
        if path == "/api/next/arena/invite":
            prefix = query.get("q", [""])[0].strip().casefold()
            online = [
                {**PLAYERS[member["hero"]], "asked": False,
                 "st": "ищет отряд" if member["hero"] in PREVIEW_DATA["lookingForSquad"] else "в сети"}
                for member in MEMBERS
                if member["online"] and member["hero"] not in SQUAD_DATA["members"]
                and member["nick"].casefold().startswith(prefix)
            ]
            squad = {**SQUAD, "lead": SQUAD_MEMBERS[0]["nick"]}
            self.send_json(response({"squad": squad, "online": online, "waiting": []}))
            return
        if path == "/api/next/arena/log":
            self.send_json(response(PREVIEW_DATA["arenaLog"]))
            return

        if path.startswith("/api/arena/"):
            self.send_json(response(PREVIEW_DATA["arenaLog"]))
            return

        if path == "/api/news" or path == "/api/news/mine":
            self.send_json(response({"rows": [], "news": [], "more": False, "next": None}))
            return
        if path.startswith("/api/news/"):
            self.send_json(response({"comments": [], "replies": [], "more": False, "next": None}))
            return

        if path.startswith(("/api/chat/", "/api/friends")):
            self.send_json(response({}))
            return

        if path == "/api/world/main":
            world = {
                "world": {"id": "main", "map": "m1", "season": 1, "mode": "offline", "params": {}},
                "rev": 1,
                "owners": {},
                "space": 0,
                "phase": "season",
                "startedAt": 1797032934731,
                "planEnd": None,
                "closed": [],
            }
            etag = '"main-1"'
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
            self.send_json({"ok": False, "error": "Not found"}, 404)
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
