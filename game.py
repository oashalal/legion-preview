"""In-memory emulation of the game API for the local preview.

Fixtures come from preview-data.json. Changes made by commands live only until
the process restarts. Server-pushed live frames are queued in the outbox and
delivered by the transport after the game lock is released.
"""

from collections import OrderedDict
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from math import hypot
from pathlib import Path
from threading import RLock, Timer
from time import time
import json


DATA_FILE = Path(__file__).resolve().parent / "preview-data.json"

# The town day/night cycle of the client: 100 minutes counted from the Unix epoch
# (dawn 10, day 50, evening 10, night 30). Values are the middle of each part.
DAY_CYCLE_MS = 100 * 60_000
DAY_PARTS_MS = {name: minute * 60_000 for name, minute in
                {"dawn": 5, "day": 35, "eve": 65, "night": 85}.items()}

STYLES = ("legion", "cats", "monkeys", "veggies", "42brothers", "cherts", "ugabugi")

# The world version: positions older than the world send the client to the map.
SPACE = 1

DOOR_RADIUS = 90
# Spawn point in the coordinates of the tavern map, not of the city.
TAVERN_SPAWN = (130, 482)
# Kept with a connection's subscriptions while it shows the tavern scene.
TAVERN_SCENE = ("scene", "tavern")
DOORS = {
    "camp": {
        "storage": (330, 838), "magic": (722, 848), "forge": (1090, 840),
        "tent": (2250, 856), "shop": (2955, 908),
    },
    "edge": {
        "magic": (1776, 1354), "hall": (3614, 1368), "auction": (1500, 1146),
        "trainer": (684, 1070), "board": (3820, 1352), "mine": (4400, 1108),
        "storage": (4172, 1732), "forge": (4040, 2340), "anvil": (4412, 2374),
        "shop": (1440, 2544), "tent": (832, 2582), "tavern": (2330, 2656),
        "guild": (3070, 2668), "gate": (2635, 2960), "fisher": (1186, 2548),
    },
}
ARRIVAL = {"camp": (1600, 1100), "edge": (2635, 2960)}

DISH_HEAL = {"bread": 120, "pie": 220, "roast": 600}
REST_SECONDS = 60
DIG_MS = 60_000
DAY_CAP_MS = 36_000_000
MINE_SIZE = 6
MINE_CELLS = {
    1: ("rock", 0), 3: ("ore", "ore_iron"), 4: ("rock", 0), 8: ("hard", 0),
    10: ("ore", "ore_copper"), 14: ("chest", 0), 17: ("rock", 0),
    21: ("rare", "ore_gold"), 26: ("glyba", 0), 29: ("rock", 0), 33: ("rock", 0),
}
POST_TABS = ("fight", "guild", "player", "system")
ROLES = ("leader", "lead", "trusted", "novice")

# Fishing. The bite arrives on a fixed schedule and the catch is always from the
# meadow town water. The fight itself is replayed from the client's key presses.
FISH_REGION = "meadow"
FISH_CAST_CAP = 30
FISH_CAST_MS = 600_000
FISH_NIB_S, FISH_BITE_S, FISH_HOOK_S = 1.5, 3.0, 2.5
FISH_SPEC = {"need": 5, "tired": 0, "zone": [0.3, 0.7], "pull": 0.02, "often": 0.35,
             "warn": 0.6, "jerk": 0.25, "back": 0.3, "line": 0.97}
# Fish of the meadow town water: id -> weight range in grams.
FISH_WEIGHTS = {"roach": (100, 400), "crucian": (200, 700), "perch": (100, 900),
                "bream": (400, 2500), "pike": (900, 6000), "hall_carp": (1000, 4000),
                "gudgeon": (30, 120)}
FISH_PARTS = ("rod", "reel", "line", "hook", "float")
# (fish, coins) for the levels 1-4 of a part.
FISH_CRAFT = ((5, 100), (8, 300), (12, 800), (18, 1500))


def fish_random(seed):
    """The seeded generator the client uses for a fight (FNV-1a and mulberry32)."""
    state = 0x811C9DC5
    for char in str(seed):
        state = (state ^ ord(char)) * 0x1000193 & 0xFFFFFFFF
    state = state or 1

    def roll():
        nonlocal state
        state = (state + 0x6D2B79F5) & 0xFFFFFFFF
        t = (state ^ state >> 15) * (state | 1) & 0xFFFFFFFF
        t ^= (t + (t ^ t >> 7) * (t | 61)) & 0xFFFFFFFF
        return (t ^ t >> 14) / 0x100000000

    return roll


def fish_fight(seed, spec, presses):
    """Replay a fight at 60 steps per second: "won", "break", "slack" or "late"."""
    roll, dt = fish_random(seed), 1 / 60
    tension, pull, left, direction, phase, tired = 0.5, 0.0, 1.2, 0, "ready", spec["tired"]
    low, high = spec["zone"]
    held, queue = 0, list(presses)
    for step in range(9000):
        while queue and queue[0][0] <= step:
            held = queue.pop(0)[1]
        pull += ((0.42 if held else -0.38) - pull) * 0.16
        tension += pull * dt
        if phase == "ready":
            tension = max(0.2, min(0.8, tension))
            left -= dt
            if left <= 0:
                phase = "calm"
            continue
        tension += spec["pull"] * dt
        if phase == "calm":
            if roll() < spec["often"] * dt:
                phase, left = "warn", spec["warn"]
                direction = -1 if roll() < spec["back"] else 1
        elif phase == "warn":
            left -= dt
            if left <= 0:
                phase, left = "jerk", 0.35 + 0.35 * roll()
        else:
            tension += direction * spec["jerk"] * (1 if (direction > 0) == bool(held) else 0.4) * dt
            left -= dt
            if left <= 0:
                phase, direction = "calm", 0
        outside = -0.15 if tension > high else -0.35 if tension < low else 1
        tired = max(0, tired + outside * dt)
        if tension >= spec["line"]:
            return "break"
        if tension <= 0:
            return "slack"
        if tired >= spec["need"]:
            return "won"
    return "late"


class GameError(Exception):
    def __init__(self, text, status=400):
        super().__init__(text)
        self.status = status


def response(data):
    return {"ok": True, "data": data}


def now_ms():
    return int(time() * 1000)


def iso(delta_days=0):
    moment = datetime.now(timezone.utc) + timedelta(days=delta_days)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def number(value, default=None):
    """A non-negative integer from client input."""
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10**12:
        raise GameError("Некорректные аргументы")
    return int(value)


class Game:
    def __init__(self, data_file=DATA_FILE):
        with data_file.open(encoding="utf-8") as source:
            data = json.load(source)
        self.lock = RLock()
        self.outbox = []
        self.replies = OrderedDict()
        self.data = data
        self.account = data["account"]
        self.home = data["homeChannel"]
        self.channels = {
            login: {"login": login, "style": login, **channel}
            for login, channel in data["channels"].items()
        }
        for login, channel in self.channels.items():
            if channel.get("daytime") not in {None, *DAY_PARTS_MS}:
                raise ValueError(f"Channel {login}: daytime must be one of {', '.join(DAY_PARTS_MS)}")

        self.hero = data["hero"]
        self.bag = data["bag"]
        self.store = data["store"]
        self.next_item = 1 + max(item["id"] for item in self.bag["items"] + self.store["items"]
                                 + self.store["ores"])
        self.sleep_until = None
        # The client opens the mine or the tavern by itself when the hero view
        # says the hero is inside, so these are reported only after entering.
        self.in_mine = False
        self.in_tavern = False
        self.journal = []

        summary = {field: self.hero[field] for field in ("nick", "cls", "level", "power")}
        self.members = [{"hero": self.hero["key"], **summary, **data["guildMembership"]},
                        *data["members"]]
        self.guild = data["guild"]
        self.guild["leader"] = self.hero["nick"]
        self.requests = data["guildRequests"]
        self.invites = []
        self.applied = []
        self.players = {
            member["hero"]: {"key": member["hero"],
                             **{field: member[field] for field in ("nick", "cls", "level", "power")}}
            for member in self.members
        }

        self.squad = list(data["squad"]["members"])
        self.waiting = []
        self.arena = data["arena"]
        self.arena["bots"] = 0
        self.arena_reports = {}
        self.arena_id = 0

        self.letters = data["post"]["letters"]
        self.lots = {}
        self.lot_seq = 0
        for lot in data["auction"]:
            self.add_lot(lot)

        self.chat = {room["id"]: [] for room in data["chatRooms"]}
        self.chat_seq = 0
        self.news = data["news"]
        self.liked = set()
        self.friends = data["friends"]

        self.mine_broken = {}
        self.mine_seq = {}
        self.dig = None
        self.dig_timer = None
        self.loot = None
        self.day_ms = 0
        self.quests = data["mineQuests"]

        self.fishing = data["fishing"]
        self.fish_seq = max((fish["n"] for fish in self.fishing["pail"]), default=0)
        self.casts_left = FISH_CAST_CAP
        self.casts_next = None
        self.cast = None
        self.fish_timers = []

    # -- shared views ---------------------------------------------------------

    def town_now(self, login):
        """Server time for the town clock, shifted to the channel's time of day."""
        now = now_ms()
        part = self.channels.get(login, {}).get("daytime") if isinstance(login, str) else None
        if part is None:
            return now
        return now - now % DAY_CYCLE_MS + DAY_PARTS_MS[part]

    def door(self):
        place = self.hero["pl"]
        near = [(hypot(place["x"] - x, place["y"] - y), name)
                for name, (x, y) in DOORS.get(place["t"], {}).items()]
        distance, name = min(near, default=(DOOR_RADIUS + 1, None))
        return name if distance <= DOOR_RADIUS else None

    def sleep_left(self):
        if self.sleep_until is None:
            return None
        left = int(self.sleep_until - time())
        if left > 0:
            return left
        self.sleep_until = None
        self.hero["hp"] = self.hero["stats"]["hp"]
        return None

    def bag_view(self):
        self.bag["used"] = sum(item["place"] == "bag" for item in self.bag["items"])
        return self.bag

    def gear(self):
        return {item["slot"]: {field: item[field] for field in ("id", "item", "enh")}
                for item in self.bag["items"] if item["place"] == "worn"}

    def place(self):
        return {**self.hero["pl"], "sp": SPACE}

    def leave_rooms(self):
        self.in_mine = self.in_tavern = False

    def hero_view(self):
        left = self.sleep_left()
        return {
            **self.hero,
            "gear": self.gear(),
            "bagUsed": self.bag_view()["used"],
            "bagSize": self.bag["size"],
            "door": self.door(),
            "pl": self.place(),
            "mn": {**self.hero["mn"], "at": self.hero["mn"]["at"] if self.in_mine else None},
            "tv": {"n": self.hero["tv"]["n"], "z": left}
                  if self.in_tavern or left is not None else None,
        }

    def me(self):
        # "news" is sent only when there are unread items, so it is omitted here.
        return {
            **self.account,
            "mine": [{"login": login, "displayName": channel["displayName"]}
                     for login, channel in self.channels.items()],
            "last": {"login": self.home, "displayName": self.channels[self.home]["displayName"]},
            "pause": None,
            "ann": None,
        }

    def service_frame(self):
        return {
            "k": "svc",
            "world": {"id": "main", "rev": 1, "space": SPACE},
            "rev": self.account["rev"],
            "open": self.account["open"],
            "can": self.account["can"],
            "shut": 0,
            "me": 0,
            "ann": None,
            "pause": {"on": False, "now": now_ms(), "warnAt": None, "why": None, "ver": None},
        }

    # -- economy and inventory ------------------------------------------------

    def log(self, kind, **row):
        self.journal.insert(0, {"at": iso(), "type": kind, "kind": kind, "reason": "preview", **row})
        del self.journal[200:]

    def pay(self, amount):
        amount = number(amount)
        if amount > self.hero["coins"]:
            raise GameError("Не хватает монет")
        self.earn(-amount)

    def earn(self, amount):
        if amount:
            self.hero["coins"] += amount
            self.log("coins", delta=amount, balance=self.hero["coins"])

    def find_item(self, item_id, items=None):
        for item in self.bag["items"] if items is None else items:
            if item["id"] == item_id:
                return item
        raise GameError("Предмет не найден")

    def make_item(self, item, n=1, enh=0, place="bag", **extra):
        self.next_item += 1
        return {"id": self.next_item, "item": item, "enh": enh, "place": place, "n": n, **extra}

    def give(self, item, n=1, enh=0, cell=None):
        if not isinstance(item, str) or not item or n < 1:
            raise GameError("Некорректные аргументы")
        place = "ore" if item.startswith("ore_") else "bag"
        if place == "ore":
            for stack in self.bag["items"]:
                if stack["place"] == "ore" and stack["item"] == item:
                    stack["n"] += n
                    return stack
        elif self.bag_view()["used"] >= self.bag["size"]:
            raise GameError("В сумке нет места")
        created = self.make_item(item, n, enh, place)
        if cell is not None:
            created["cell"] = number(cell)
        self.bag["items"].append(created)
        return created

    def take_from(self, items, item_id, n=None):
        """Remove n pieces of a stack and return them as a separate record."""
        item = self.find_item(item_id, items)
        n = item["n"] if n is None else number(n)
        if not 0 < n <= item["n"]:
            raise GameError("Столько предметов нет")
        if n == item["n"]:
            items.remove(item)
            return item
        item["n"] -= n
        self.next_item += 1
        return {**item, "id": self.next_item, "n": n}

    def store_view(self):
        return self.store

    def window(self, result=None, store=False):
        win = {"view": self.hero_view(), "bag": self.bag_view()}
        if store:
            win["store"] = self.store_view()
        data = {"win": win}
        if result is not None:
            data.update(result)
            data["r"] = result
        return data

    @staticmethod
    def lines(args):
        """Shop lines as (item id, count or None): accepts ids, pairs or objects."""
        raw = args.get("lines")
        if not isinstance(raw, list) or not raw:
            raise GameError("Некорректные аргументы")
        parsed = []
        for line in raw:
            if isinstance(line, dict):
                parsed.append((line.get("id"), line.get("n")))
            elif isinstance(line, list) and line:
                parsed.append((line[0], line[1] if len(line) > 1 else None))
            else:
                parsed.append((line, None))
        return parsed

    # -- commands -------------------------------------------------------------

    def command(self, name, args, req=None):
        """Run one command once per request id. Returns (status, payload)."""
        if not isinstance(args, dict):
            args = {}
        with self.lock:
            key = req if isinstance(req, str) else None
            if key is not None and key in self.replies:
                return self.replies[key]
            handler = getattr(self, "cmd_" + name.replace(".", "_"), None) if isinstance(name, str) else None
            try:
                # Unknown commands stay successful no-ops.
                data = {} if handler is None else handler(args)
                result = 200, response(deepcopy(data))
            except GameError as error:
                result = error.status, {"ok": False, "error": str(error)}
            except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                result = 400, {"ok": False, "error": "Некорректные аргументы"}
            if key is not None:
                self.replies[key] = result
                while len(self.replies) > 256:
                    self.replies.popitem(last=False)
            return result

    # shops, storage, anvil and tent

    def cmd_shopBuy(self, args):
        n = number(args.get("n"), 1)
        cost = number(args.get("price")) * n
        if cost > self.hero["coins"]:
            raise GameError("Не хватает монет")
        bought = self.give(args.get("item"), n, cell=args.get("cell"))
        self.pay(cost)
        self.log("items", items=[{"id": bought["id"], "item": bought["item"], "n": n}])
        return self.window({"id": bought["id"], "n": n})

    def cmd_shopSell(self, args):
        total = number(args.get("total"))
        lines = self.lines(args)
        # Check every line on a copy so that a bad one changes nothing.
        trial = deepcopy(self.bag["items"])
        for item_id, n in lines:
            if self.take_from(trial, item_id, n)["place"] == "worn":
                raise GameError("Сначала сними предмет")
        for item_id, n in lines:
            self.take_from(self.bag["items"], item_id, n)
        self.earn(total)
        return self.window({"total": total})

    def cmd_repair(self, args):
        items = [self.find_item(item_id) for item_id, _ in self.lines(args)]
        self.pay(args.get("total"))
        for item in items:
            item["dur"] = 100
        return self.window({"repaired": len(items)})

    def cmd_move(self, args):
        item = self.find_item(args.get("id"))
        cell = number(args.get("cell"))
        for other in self.bag["items"]:
            if other is not item and other["place"] == item["place"] and other.get("cell") == cell:
                if "cell" in item:
                    other["cell"] = item["cell"]
                else:
                    other.pop("cell")
        item["cell"] = cell
        return self.window()

    @staticmethod
    def arrange(items, place, by):
        chosen = sorted((item for item in items if item["place"] == place),
                        key=lambda item: (-item["enh"], item["item"]) if by == "enh"
                        else (item["item"], -item["enh"]))
        for cell, item in enumerate(chosen):
            item["cell"] = cell

    def cmd_sort(self, args):
        self.arrange(self.bag["items"], "bag", args.get("by"))
        return self.window()

    def cmd_enchant(self, args):
        item = self.find_item(args.get("id"))
        if item["enh"] >= 15:
            raise GameError("Достигнута максимальная заточка")
        self.pay(args.get("price"))
        item["enh"] += 1
        return self.window({"enh": item["enh"], "result": "up"})

    def cmd_sealCraft(self, args):
        level = number(args.get("n"))
        price = number(args.get("price"))
        if price > self.hero["coins"]:
            raise GameError("Не хватает монет")
        seal = self.give(f"aurus_seal_{level}")
        self.pay(price)
        return self.window({"id": seal["id"], "item": seal["item"]})

    def store_move(self, args, put):
        source, target = (self.bag["items"], self.store["items"])
        if not put:
            source, target = target, source
            if not any(item["id"] == args.get("id") for item in source):
                source = self.store["ores"]
        item = self.find_item(args.get("id"), source)
        if item["place"] == "worn":
            raise GameError("Сначала сними предмет")
        ore = item["item"].startswith("ore_")
        if put:
            target = self.store["ores" if ore else "items"]
            if not ore and len(target) >= self.store["size"]:
                raise GameError("На складе нет места")
        elif not ore and self.bag_view()["used"] >= self.bag["size"]:
            raise GameError("В сумке нет места")
        left = item["n"]
        moved = self.take_from(source, item["id"], args.get("n"))
        left -= moved["n"]
        moved["place"] = "ore" if ore else ("store" if put else "bag")
        moved.pop("cell", None)
        if args.get("cell") is not None:
            moved["cell"] = number(args["cell"])
        target.append(moved)
        return moved["n"], left

    def cmd_storePut(self, args):
        moved, left = self.store_move(args, True)
        return self.window({"moved": moved, "left": left}, store=True)

    def cmd_storeTake(self, args):
        took, left = self.store_move(args, False)
        return self.window({"took": took, "left": left}, store=True)

    def cmd_storeAll(self, args):
        put = args.get("dir") == "put"
        if put:
            ids = [item["id"] for item in self.bag["items"] if item["place"] in ("bag", "ore")]
        else:
            ids = [item["id"] for item in self.store["items"] + self.store["ores"]]
        moved = left = 0
        for item_id in ids:
            try:
                self.store_move({"id": item_id}, put)
                moved += 1
            except GameError:
                left += 1
        return self.window({"moved": moved, "left": left}, store=True)

    def cmd_storeExpand(self, args):
        self.pay(args.get("price"))
        self.store["size"] += 10
        self.store["buys"] += 1
        return self.window(store=True)

    def cmd_storeCoins(self, args):
        n = number(args.get("n"))
        if args.get("dir") == "put":
            self.pay(n)
            self.store["coins"] += n
        else:
            if n > self.store["coins"]:
                raise GameError("Не хватает монет")
            self.store["coins"] -= n
            self.earn(n)
        return self.window(store=True)

    def cmd_storeMove(self, args):
        item = self.find_item(args.get("id"), self.store["items"])
        cell = number(args.get("cell"))
        for other in self.store["items"]:
            if other is not item and other.get("cell") == cell:
                other["cell"] = item.get("cell", cell)
        item["cell"] = cell
        return self.window(store=True)

    def cmd_storeSort(self, args):
        self.arrange(self.store["items"], "store", args.get("by"))
        return self.window(store=True)

    def look(self, style):
        if style not in STYLES:
            raise GameError("Неизвестный стиль")
        return self.hero["looks"][style]

    def cmd_lookBuy(self, args):
        look = self.look(args.get("style"))
        items, pick = args.get("items"), args.get("pick")
        if not isinstance(items, list) or not isinstance(pick, dict):
            raise GameError("Некорректные аргументы")
        self.pay(args.get("price"))
        look["owned"] = (look["owned"] + [item for item in items if item not in look["owned"]])[:500]
        look["pick"] = pick
        return self.window()

    def cmd_lookWear(self, args):
        look = self.look(args.get("style"))
        if not isinstance(args.get("pick"), dict):
            raise GameError("Некорректные аргументы")
        look["pick"] = args["pick"]
        return self.window()

    # tavern

    def rest_reply(self):
        return {"hp": self.hero["hp"], "coins": self.hero["coins"], "left": self.sleep_left()}

    def check_hurt(self):
        if self.hero["hp"] >= self.hero["stats"]["hp"]:
            raise GameError("Вы здоровы")

    def cmd_tavernEnter(self, args):
        self.in_mine, self.in_tavern = False, True
        return {"n": self.hero["tv"]["n"]}

    def cmd_tavernEat(self, args):
        heal = DISH_HEAL[args.get("dish")]
        self.check_hurt()
        self.pay(args.get("price"))
        self.hero["hp"] = min(self.hero["stats"]["hp"], self.hero["hp"] + heal)
        return self.rest_reply()

    def cmd_tavernRest(self, args):
        self.check_hurt()
        self.pay(args.get("price"))
        self.sleep_until = time() + REST_SECONDS
        return self.rest_reply()

    def cmd_tavernWake(self, args):
        self.sleep_until = None
        return {"hp": self.hero["hp"]}

    def cmd_tavernLeave(self, args):
        self.sleep_until = None
        self.in_tavern = False
        return {}

    # mine

    def mine_key(self, m, fl):
        return f"mine:{number(m)}:{number(fl)}"

    def mine_floor(self, m, fl):
        key = self.mine_key(m, fl)
        broken = self.mine_broken.get(key, set())
        cells = []
        for cell in range(MINE_SIZE * MINE_SIZE):
            kind, arg = ("void", 0) if cell in broken else MINE_CELLS.get(cell, ("void", 0))
            cells.append([cell, kind, arg])
        return {
            "k": "f", "key": key, "e": 1, "s": self.mine_seq.get(key, 0),
            "d": {"w": MINE_SIZE, "h": MINE_SIZE, "fl": fl, "wk": self.week(), "open": 1,
                  "vis": cells, "act": [], "glyba": 1},
        }

    @staticmethod
    def week():
        return int(time() // (7 * 86400))

    def finish_dig(self):
        """Break the dug cell once its time has passed."""
        dig = self.dig
        if dig is None or now_ms() < dig["te"]:
            return
        self.dig = None
        key = self.mine_key(dig["m"], dig["fl"])
        kind, arg = MINE_CELLS.get(dig["c"], ("void", 0))
        broken = self.mine_broken.setdefault(key, set())
        if kind == "void" or dig["c"] in broken:
            return
        broken.add(dig["c"])
        self.mine_seq[key] = self.mine_seq.get(key, 0) + 1
        ore = {arg: 5} if kind in ("ore", "rare") else {}
        coins = 50 if kind == "chest" else 0
        self.loot = {"c": coins, "xp": 10, "o": ore, "prize": []}
        for name, amount in ore.items():
            self.give(name, amount)
        self.earn(coins)
        self.hero["mn"]["xp"] += 10
        self.day_ms += DIG_MS
        self.outbox.append((("mine", key), {
            "k": "d", "key": key, "e": 1, "s": self.mine_seq[key],
            "d": [["b", dig["c"], [], [[dig["c"], "void", 0]]]],
        }))

    def dig_elapsed(self):
        with self.lock:
            self.finish_dig()
        self.flush()

    def take_loot(self):
        loot, self.loot = self.loot, None
        return loot

    def cmd_mineEnter(self, args):
        self.finish_dig()
        # The town scene enters without arguments: resume at the saved floor.
        saved_m, saved_fl = self.hero["mn"]["at"] or [1, 1]
        m, fl = number(args.get("m"), saved_m), number(args.get("fl"), saved_fl)
        self.hero["mn"]["at"] = [m, fl]
        self.in_mine, self.in_tavern = True, False
        return {"at": [m, fl], "depth": fl, "mn": self.hero["mn"], "dayMs": self.day_ms,
                "dayCap": DAY_CAP_MS, "dig": self.dig, "loot": self.take_loot(), "q": self.quests}

    def cmd_mineDig(self, args):
        self.finish_dig()
        m, fl = self.hero["mn"]["at"] or [1, 1]
        fl = number(args.get("fl"), fl)
        cell = number(args.get("c"))
        now = now_ms()
        if self.dig_timer is not None:
            self.dig_timer.cancel()
        self.dig = {"id": now, "m": m, "wk": self.week(), "fl": fl, "c": cell, "p": 0, "a0": 0,
                    "t0": now, "te": now + DIG_MS}
        self.dig_timer = Timer(DIG_MS / 1000 + 0.05, self.dig_elapsed)
        self.dig_timer.daemon = True
        self.dig_timer.start()
        reply = {"te": self.dig["te"], "t0": now, "id": self.dig["id"], "q": self.quests}
        loot = self.take_loot()
        if loot:
            reply["loot"] = loot
        return reply

    def cmd_mineStop(self, args):
        self.finish_dig()
        if self.dig_timer is not None:
            self.dig_timer.cancel()
        self.dig = None
        loot = self.take_loot()
        return {"loot": loot, "q": self.quests} if loot else {"q": self.quests}

    def cmd_minePick(self, args):
        level = number(args.get("to"))
        if level > 5:
            raise GameError("Лучшей кирки нет")
        self.pay(args.get("price"))
        self.hero["mn"]["pick"] = level
        return {}

    def cmd_mineHelmet(self, args):
        self.pay(args.get("price"))
        self.hero["mn"]["hl"] = 1
        return {}

    def cmd_mineObag(self, args):
        self.pay(args.get("price"))
        self.hero["mn"]["obag"] = self.bag["obag"] = 1
        return {}

    def cmd_mineQuests(self, args):
        return {"q": self.quests}

    def cmd_mineQuest(self, args):
        for quest in self.quests["d"] + self.quests["w"]:
            if quest["id"] == args.get("id"):
                if quest["got"] or not quest["done"]:
                    raise GameError("Награда недоступна")
                quest["got"] = True
                self.earn(quest["coins"])
                return {"q": self.quests}
        raise GameError("Задание не найдено")

    def cmd_mineWeek(self, args):
        m, fl = self.hero["mn"]["at"] or [1, 1]
        return {"wk": self.week(), "rows": [[m, 1, 42.0, fl]], "here": [m, fl]}

    # fishing

    def casts(self):
        """Casts left and the milliseconds until the next refill."""
        now = now_ms()
        while self.casts_next is not None and now >= self.casts_next:
            self.casts_left += 1
            self.casts_next = (None if self.casts_left >= FISH_CAST_CAP
                               else self.casts_next + FISH_CAST_MS)
        left = {"left": self.casts_left}
        if self.casts_next is not None:
            left["next"] = self.casts_next - now
        return left

    def fish_view(self):
        return {
            "now": now_ms(), "town": self.hero["pl"]["t"], "land": FISH_REGION,
            "nature": FISH_REGION, "door": True, "coins": self.hero["coins"],
            "pail": self.fishing["pail"], "gear": self.fishing["gear"], "casts": self.casts(),
            "best": self.fishing["best"],
        }

    def fish_window(self):
        return self.window({"fish": self.fish_view()})

    def stop_fish_timers(self):
        for timer in self.fish_timers:
            timer.cancel()
        self.fish_timers = []

    def push_fish(self, n, **event):
        with self.lock:
            cast = self.cast
            if cast is None or cast["n"] != n or "seed" in cast:
                return
            if "bite" in event:
                cast["bitten"] = time()
            if "away" in event:
                self.cast = None
                event["away"] = {"casts": self.casts()}
            self.outbox.append((None, {"k": "fish", "n": n, **event}))
        self.flush()

    def cmd_fishCast(self, args):
        self.casts()
        if not self.casts_left:
            raise GameError("Забросы кончились")
        force = args.get("force")
        if isinstance(force, bool) or not isinstance(force, (int, float)) or not 0 <= force <= 1:
            raise GameError("Некорректные аргументы")
        self.casts_left -= 1
        self.casts_next = self.casts_next or now_ms() + FISH_CAST_MS
        self.stop_fish_timers()
        self.fish_seq += 1
        n = self.fish_seq
        self.cast = {"n": n, "bitten": None}
        for delay, event in ((FISH_NIB_S, {"nib": 400}), (FISH_BITE_S, {"bite": True}),
                             (FISH_BITE_S + FISH_HOOK_S, {"away": True})):
            timer = Timer(delay, self.push_fish, (n,), event)
            timer.daemon = True
            timer.start()
            self.fish_timers.append(timer)
        zone = "far" if force >= 0.8 else "mid" if force >= 0.4 else "near"
        return {"n": n, "zone": zone, "casts": self.casts()}

    def current_cast(self, args):
        if self.cast is None or self.cast["n"] != args.get("n"):
            raise GameError("Заброс уже закончился")
        return self.cast

    def cmd_fishHook(self, args):
        cast = self.current_cast(args)
        self.stop_fish_timers()
        if cast["bitten"] is None:
            self.cast = None
            return {"why": "early", "casts": self.casts()}
        cast["seed"] = f"preview-{cast['n']}"
        return {"seed": cast["seed"], "spec": FISH_SPEC, "perfect": time() - cast["bitten"] < 0.8}

    def cmd_fishLand(self, args):
        cast = self.current_cast(args)
        presses = args.get("presses")
        if "seed" not in cast or not isinstance(presses, list) or len(presses) > 2000:
            raise GameError("Некорректные аргументы")
        end = fish_fight(cast["seed"], FISH_SPEC, presses)
        self.cast = None
        reply = {"n": cast["n"], "end": end, "casts": self.casts()}
        if end == "won":
            fish = list(FISH_WEIGHTS)[cast["n"] % len(FISH_WEIGHTS)]
            low, high = FISH_WEIGHTS[fish]
            grams = low + int((high - low) * fish_random(cast["seed"] + fish)())
            best = self.fishing["best"].get(fish)
            caught = {"n": cast["n"], "fish": fish, "g": grams}
            self.fishing["pail"].append(dict(caught))
            if best is None:
                caught["first"] = True
            elif grams > best:
                caught["record"] = True
            self.fishing["best"][fish] = max(grams, best or 0)
            reply["fish"] = caught
        return reply

    def cmd_fishShoo(self, args):
        return {"casts": self.casts()}

    def take_fish(self, ids):
        """Fish of the pail by their numbers; all of them or an error."""
        if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids):
            raise GameError("Некорректные аргументы")
        chosen = [fish for fish in self.fishing["pail"] if fish["n"] in ids]
        if len(chosen) != len(ids):
            raise GameError("Этой рыбы уже нет в ведре")
        return chosen

    def drop_fish(self, chosen):
        self.fishing["pail"][:] = [fish for fish in self.fishing["pail"] if fish not in chosen]

    def cmd_fishSell(self, args):
        chosen, total = self.take_fish(args.get("ids")), number(args.get("sum"))
        self.drop_fish(chosen)
        self.earn(total)
        return self.fish_window()

    def craft_target(self, args):
        """The part being made: (region, part index, current level, fish still needed)."""
        region, part = args.get("set"), args.get("part")
        if not isinstance(region, str) or part not in FISH_PARTS:
            raise GameError("Некорректные аргументы")
        gear, index = self.fishing["gear"], FISH_PARTS.index(part)
        level = gear["levels"].get(region, [0] * 5)[index]
        if level >= len(FISH_CRAFT) or args.get("level") != level + 1:
            raise GameError("Этот уровень сделать нельзя")
        given = gear["given"].get(region, [0] * 5)[index]
        return region, index, level, FISH_CRAFT[level][0] - given

    def cmd_fishGive(self, args):
        region, index, _, needed = self.craft_target(args)
        chosen = self.take_fish(args.get("ids"))
        if len(chosen) > needed:
            raise GameError("Столько рыбы не нужно")
        self.drop_fish(chosen)
        self.fishing["gear"]["given"].setdefault(region, [0] * 5)[index] += len(chosen)
        return self.fish_window()

    def cmd_fishCraft(self, args):
        region, index, level, needed = self.craft_target(args)
        chosen = self.take_fish(args.get("ids")) if needed else []
        if len(chosen) != needed:
            raise GameError("Мало рыбы")
        self.pay(FISH_CRAFT[level][1])
        self.drop_fish(chosen)
        gear = self.fishing["gear"]
        gear["levels"].setdefault(region, [0] * 5)[index] = level + 1
        gear["given"].setdefault(region, [0] * 5)[index] = 0
        return self.fish_window()

    def cmd_fishRig(self, args):
        gear = self.fishing["gear"]
        cur = number(args.get("cur"))
        if cur >= len(gear["kits"]):
            raise GameError("Некорректные аргументы")
        if "kit" in args:
            kit = args["kit"]
            if not isinstance(kit, list) or len(kit) != len(FISH_PARTS) or any(
                    region is not None and not gear["levels"].get(region, [0] * 5)[index]
                    for index, region in enumerate(kit)):
                raise GameError("Эта деталь ещё не сделана")
            gear["kits"][cur] = kit
        gear["cur"] = cur
        return self.window({"gear": gear, "fish": self.fish_view()})

    # tavern tables

    def mini_view(self):
        """The lobby of the tavern tables. Matches themselves are not emulated."""
        game = {"all": 0, "npc": 0, "max": 20, "npcMax": 20}
        return {
            "me": {"hero": self.hero["key"], "coins": self.hero["coins"],
                   "level": self.hero["level"], "mute": False, "on": None,
                   "at": {"n": self.hero["tv"]["n"]} if self.in_tavern else None,
                   "games": {name: game for name in ("dice", "wrestle", "fint")}},
            "table": None, "last": None, "ask": None, "foe": None,
        }

    def no_matches(self, args):
        raise GameError("Партии за столами в превью пока не эмулируются")

    cmd_miniOpen = cmd_miniCall = no_matches

    # post

    @staticmethod
    def tab_of(letter):
        return letter["kind"] if letter["kind"] in ("fight", "guild", "player") else "system"

    def post_unread(self):
        unread = dict.fromkeys(POST_TABS, 0)
        for letter in self.letters:
            if not letter["read"]:
                unread[self.tab_of(letter)] += 1
        return unread

    def post_view(self, tab):
        tab = tab if tab in POST_TABS else "system"
        letters = [letter for letter in self.letters if self.tab_of(letter) == tab]
        return {"tab": tab, "letters": letters, "more": False, "unread": self.post_unread(),
                "total": len(self.letters), "max": 20}

    def letter(self, args):
        wanted = args.get("letter", args.get("id"))
        for letter in self.letters:
            if letter["id"] == wanted:
                return letter
        raise GameError("Письмо не найдено")

    def collect(self, letter):
        if letter["took"]:
            return []
        free = self.bag["size"] - self.bag_view()["used"]
        if sum(not item["item"].startswith("ore_") for item in letter["items"]) > free:
            raise GameError("В сумке нет места")
        received = []
        for item in letter["items"]:
            stack = self.give(item["item"], item["n"], item["enh"])
            received.append({"id": stack["id"], "item": item["item"], "n": item["n"]})
        self.earn(letter["coins"])
        self.hero["tokens"] += letter["tokens"]
        letter.update(took=True, read=True, items=[])
        return received

    def cmd_postTake(self, args):
        return self.collect(self.letter(args)) or None

    def cmd_postTakeAll(self, args):
        taken = left = 0
        why = None
        for letter in self.letters:
            attached = letter["items"] or letter["coins"] or letter["tokens"]
            if self.tab_of(letter) != args.get("tab") or letter["took"] or not attached:
                continue
            try:
                self.collect(letter)
                taken += 1
            except GameError as error:
                left, why = left + 1, str(error)
        result = {"letters": taken, "left": left}
        if why:
            result["why"] = why
        return result

    def cmd_postRead(self, args):
        self.letter(args)["read"] = True
        return {}

    def cmd_postDel(self, args):
        self.letters.remove(self.letter(args))
        return {}

    def cmd_postDelRead(self, args):
        self.letters[:] = [letter for letter in self.letters
                           if not (letter["read"] and self.tab_of(letter) == args.get("tab"))]
        return {}

    # auction

    def add_lot(self, lot):
        self.lot_seq += 1
        hours = lot.get("hours", 24)
        self.lots[self.lot_seq] = {
            "key": self.lot_seq, "lot": self.lot_seq, "enh": lot.get("enh", 0), "n": lot.get("n", 1),
            "price": lot["price"], "bids": 0, "end": now_ms() + hours * 3_600_000,
            "item": lot["item"], "seller": lot["seller"], "buyout": lot.get("buyout"),
            "buyOpen": lot.get("buyout") is not None, "mine": lot.get("mine", False),
            "lead": False, "hist": [], "done": None,
        }
        return self.lots[self.lot_seq]

    @staticmethod
    def lot_row(lot):
        return {key: value for key, value in lot.items() if key not in ("hist", "done")}

    def lot_of(self, args):
        lot = self.lots.get(args.get("lot"))
        if lot is None or lot["done"] or lot["end"] <= now_ms():
            raise GameError("Этот лот уже ушёл с торгов")
        return lot

    @staticmethod
    def min_bid(lot):
        return lot["price"] + max(1, lot["price"] // 20) if lot["bids"] else lot["price"]

    def lot_frame(self, key):
        lot = self.lots.get(key)
        data = None
        if lot is not None:
            data = {
                "price": lot["price"], "bids": lot["bids"], "end": lot["end"], "lead": lot["lead"],
                "leadHero": self.hero["key"] if lot["lead"] else None, "min": self.min_bid(lot),
                "buyOpen": lot["buyOpen"], "hist": lot["hist"],
            }
            if lot["done"]:
                data["done"] = lot["done"]
        version = 0 if lot is None else lot["bids"] * 2 + bool(lot["done"])
        return {"k": "lot", "key": key, "v": version, "data": data}

    def lot_changed(self, lot):
        self.outbox.append((("lot", lot["key"]), deepcopy(self.lot_frame(lot["key"]))))

    def cmd_auc_bid(self, args):
        lot = self.lot_of(args)
        if lot["mine"]:
            raise GameError("Это твой лот")
        amount = number(args.get("pay"))
        if amount < self.min_bid(lot):
            raise GameError("Ставка слишком мала")
        held = lot["price"] if lot["lead"] else 0
        if amount - held > self.hero["coins"]:
            raise GameError("Не хватает монет")
        self.earn(held - amount)
        lot.update(price=amount, bids=lot["bids"] + 1, lead=True)
        if args.get("auto"):
            lot["max"] = number(args.get("max"))
        lot["hist"].insert(0, {"nick": self.hero["nick"], "sum": amount, "t": now_ms()})
        self.lot_changed(lot)
        return {}

    def cmd_auc_buy(self, args):
        lot = self.lot_of(args)
        if lot["mine"] or not lot["buyOpen"] or number(args.get("price")) != lot["buyout"]:
            raise GameError("Выкуп недоступен")
        held = lot["price"] if lot["lead"] else 0
        if lot["buyout"] - held > self.hero["coins"]:
            raise GameError("Не хватает монет")
        self.give(lot["item"], lot["n"], lot["enh"])
        self.earn(held - lot["buyout"])
        lot.update(done="sold", price=lot["buyout"], lead=True)
        self.lot_changed(lot)
        return {}

    def cmd_auc_raise(self, args):
        lot = self.lot_of(args)
        limit = number(args.get("max"))
        if not lot["lead"] or limit < lot["price"]:
            raise GameError("Нельзя изменить автоставку")
        lot["max"] = limit
        self.lot_changed(lot)
        return {}

    def cmd_auc_sell(self, args):
        start = number(args.get("start"))
        buyout = None if args.get("buyout") is None else number(args["buyout"])
        hours = number(args.get("hours"))
        if not start or not 0 < hours <= 168 or (buyout is not None and buyout < start):
            raise GameError("Некорректные аргументы")
        item = self.find_item(args.get("id"))
        if item["place"] == "worn":
            raise GameError("Сначала сними предмет")
        seen = args.get("seen")
        if isinstance(seen, dict) and (seen.get("item"), seen.get("enh")) != (item["item"], item["enh"]):
            raise GameError("Предмет изменился")
        sold = self.take_from(self.bag["items"], item["id"], args.get("n"))
        self.add_lot({"item": sold["item"], "enh": sold["enh"], "n": sold["n"], "price": start,
                      "buyout": buyout, "hours": hours, "seller": self.hero["nick"], "mine": True})
        return {}

    def cmd_auc_cancel(self, args):
        lot = self.lot_of(args)
        if not lot["mine"] or lot["bids"]:
            raise GameError("Этот лот нельзя снять")
        self.give(lot["item"], lot["n"], lot["enh"])
        lot["done"] = "cancel"
        self.lot_changed(lot)
        return {}

    def auction_view(self, query):
        def param(name):
            return query.get(name, [""])[0]

        tab = param("tab") or "all"
        rows = [lot for lot in self.lots.values() if not lot["done"] and lot["end"] > now_ms()]
        mine = [lot for lot in rows if lot["mine"]]
        bids = [lot for lot in rows if lot["lead"]]
        rows = {"mine": mine, "bids": bids, "sell": []}.get(tab, rows)
        for name, keep in (("pmin", lambda lot, v: lot["price"] >= v),
                           ("pmax", lambda lot, v: lot["price"] <= v),
                           ("enh", lambda lot, v: lot["enh"] >= v)):
            with suppress(ValueError):
                limit = int(param(name))
                rows = [lot for lot in rows if keep(lot, limit)]
        if "price" in param("sort"):
            rows = sorted(rows, key=lambda lot: lot["price"], reverse="desc" in param("sort"))
        return {"rows": [self.lot_row(lot) for lot in rows], "next": None,
                "my": {"lots": len(mine), "bids": len(bids),
                       "held": sum(lot["price"] for lot in bids)}}

    def lot_view(self, query):
        with suppress(ValueError):
            lot = self.lots.get(int(query.get("id", [""])[0]))
            if lot is not None:
                return {"lot": {"row": self.lot_row(lot), "hist": lot["hist"],
                                "seller": {"nick": lot["seller"], "ch": self.home}}}
        raise GameError("Этот лот уже ушёл с торгов")

    # arena

    def team(self, keys):
        return [
            {
                **self.players[key],
                "lead": index == 0,
                "style": self.home,
                "card": {"power": self.players[key]["power"]},
                "gear": self.gear() if key == self.hero["key"] else {},
                "stats": self.hero["stats"],
                "ab": [],
            }
            for index, key in enumerate(keys)
        ]

    def squad_view(self):
        members = self.team(self.squad)
        return {"id": self.data["squad"]["id"], "tag": self.data["squad"]["tag"],
                "lead": members[0]["key"], "members": members,
                "power": sum(member["power"] for member in members), "full": len(members) >= 5}

    def offers(self):
        result = []
        for offer in self.arena["offers"]:
            team = self.team(offer["def"])
            result.append({**offer, "def": team, "lead": team[0]["nick"],
                           "power": sum(member["power"] for member in team)})
        return result

    def arena_me(self):
        summary = {field: self.hero[field] for field in ("key", "nick", "cls", "level", "power")}
        return {**self.arena["me"], **summary, "hero": True, "canBots": True,
                "bots": self.arena["bots"], "look": None, "place": self.arena["week"]["me"]["place"],
                "why": None, "squad": self.squad_view()}

    def arena_view(self):
        week = {"est": 0, **self.arena["week"]}
        return {**self.arena, "me": self.arena_me(), "offers": self.offers(), "week": week}

    def arena_week(self):
        week = self.arena["week"]
        return {"w": self.week(), "endAt": week["endAt"], "from": 0, "count": 0, "given": False,
                "rows": week["list"], "me": week["me"]}

    def arena_invite(self, prefix):
        prefix = prefix.strip().casefold()
        online = [
            {**self.players[member["hero"]], "asked": member["hero"] in self.waiting,
             "st": "ищет отряд" if member["hero"] in self.data["lookingForSquad"] else "в сети"}
            for member in self.members
            if member["online"] and member["hero"] not in self.squad
            and member["nick"].casefold().startswith(prefix)
        ]
        squad = self.squad_view()
        squad["lead"] = squad["members"][0]["nick"]
        return {"squad": squad, "online": online,
                "waiting": [self.players[key] for key in self.waiting if key in self.players]}

    def cmd_arena_fight(self, args):
        log = self.data["arenaLog"]
        offers = self.offers()
        offer = None
        if args.get("revenge") is not None:
            report = self.arena_reports.get(args["revenge"])
            offer = next((o for o in offers if report and o["tag"] == report["foe"]["tag"]), None)
        else:
            offer = next((o for o in offers if o["key"] == args.get("offer")), None)
        if offer is None:
            raise GameError("Соперник не найден")
        today = self.arena["me"]["today"]
        if today["left"] <= 0:
            raise GameError("Бои на сегодня закончились")
        squad = self.squad_view()
        win = squad["power"] >= offer["power"]
        delta = offer["win"] if win else -offer["lose"]
        rounds = 3
        lines = ["Бой начался", "Отряды обменялись ударами",
                 "Победа твоего отряда" if win else "Отряд соперника сильнее"]
        today["left"] -= 1
        today["wins"] += win
        self.arena["me"]["rating"] += delta
        log["wins" if win else "losses"] += 1
        log["isNew"] = True
        self.arena_id += 1
        row = {"id": self.arena_id, "side": "atk", "win": win, "d": delta, "sq": squad["id"],
               "tag": offer["tag"], "at": iso(), "test": True, "team": offer["def"],
               "isNew": True, "revenge": False}
        log["rows"].insert(0, row)
        health = squad["power"]
        self.arena_reports[self.arena_id] = {
            "id": self.arena_id, "at": row["at"], "side": "atk", "win": win, "d": delta,
            "me": {"name": self.hero["nick"], "tag": squad["tag"], "style": self.home,
                   "team": squad["members"], "hp": health if win else 0, "hpMax": health},
            "foe": {"name": offer["lead"], "tag": offer["tag"], "style": self.home,
                    "team": offer["def"], "hp": 0 if win else offer["power"],
                    "hpMax": offer["power"]},
        }
        return {"win": win, "d": delta, "rounds": rounds, "log": lines, "foe": offer["def"]}

    def cmd_arena_bots(self, args):
        if args.get("op") == "add":
            self.arena["bots"] = min(100, self.arena["bots"] + number(args.get("n"), 1))
        else:
            self.arena["bots"] = 0
        return {}

    def cmd_arena_def(self, args):
        order = args.get("order")
        if not isinstance(order, list) or len(order) > 5:
            raise GameError("Некорректные аргументы")
        self.arena["me"]["def"] = order + [None] * (5 - len(order))
        return {}

    def cmd_arena_chest(self, args):
        today = self.arena["me"]["today"]
        wins = args.get("wins")
        step = next((s for s in self.arena["rules"]["steps"] if s["wins"] == wins), None)
        if step is None or today["wins"] < wins or wins in today["got"]:
            raise GameError("Награда недоступна")
        today["got"].append(wins)
        self.earn(step["coins"])
        return {}

    def cmd_arena_buy(self, args):
        today = self.arena["me"]["today"]
        self.pay(today["price"])
        today["left"] += 1
        today["buy"] += 1
        return {}

    def cmd_arena_refresh(self, args):
        refresh = self.arena["me"]["refresh"]
        self.pay(number(args.get("price"), 0))
        refresh["left"] = max(0, refresh["left"] - 1)
        self.arena["offers"].append(self.arena["offers"].pop(0))
        return {}

    def cmd_arena_invite(self, args):
        nick = str(args.get("nick", "")).casefold()
        for key, player in self.players.items():
            if player["nick"].casefold() == nick and key not in self.squad:
                if key not in self.waiting:
                    self.waiting.append(key)
                return {}
        raise GameError("Игрок не найден")

    def cmd_arena_kick(self, args):
        key = args.get("key")
        if key == self.hero["key"]:
            raise GameError("Нельзя исключить себя")
        if key in self.waiting:
            self.waiting.remove(key)
        if key in self.squad:
            self.squad.remove(key)
        return {}

    def cmd_arena_accept(self, args):
        return self.answer_squad(args)

    def cmd_arena_decline(self, args):
        return self.answer_squad(args)

    def answer_squad(self, args):
        invites = self.arena["me"]["invites"]
        invites[:] = [invite for invite in invites
                      if not isinstance(invite, dict) or invite.get("sq") != args.get("sq")]
        return {}

    def cmd_arena_leave(self, args):
        self.squad = [self.hero["key"]]
        self.waiting.clear()
        return {}

    def cmd_arena_seen(self, args):
        log = self.data["arenaLog"]
        log["isNew"] = False
        for row in log["rows"]:
            row["isNew"] = False
        self.arena["me"]["newDef"] = 0
        return {}

    # guild

    def guild_full(self):
        return {**self.guild, "members": len(self.members), "requests": len(self.requests)}

    def guild_view(self):
        own = next((m for m in self.members if m["hero"] == self.hero["key"]), None)
        guild = self.guild_full() if own else None
        me = {"hero": self.hero["key"], "level": self.hero["level"],
              "guild": guild and guild["id"], "role": own and own["role"],
              "invites": self.invites, "applied": self.applied, "rejoinAt": None,
              "createAt": None, "tasks": []}
        # The flat fields keep the shape the preview served before "me" was added.
        return {**me, "guild": guild, "me": me}

    def member(self, key):
        for member in self.members:
            if member["hero"] == key:
                return member
        raise GameError("Участник не найден")

    def join_own(self):
        if not any(m["hero"] == self.hero["key"] for m in self.members):
            summary = {field: self.hero[field] for field in ("nick", "cls", "level", "power")}
            self.members.insert(0, {"hero": self.hero["key"], **summary, "role": "novice",
                                    "online": True, "joined": iso()})

    def cmd_gCreate(self, args):
        name, tag = str(args.get("name", "")).strip(), str(args.get("tag", "")).strip()
        if not name or not tag:
            raise GameError("Укажи название и тег")
        self.guild.update(id=self.guild["id"] + 1, name=name, tag=tag, level=1, xp=0,
                          emblem=args.get("emblem", "e1"), open=bool(args.get("open")),
                          leader=self.hero["nick"], descr="", notice="")
        self.members.clear()
        self.requests.clear()
        self.join_own()
        self.members[0]["role"] = "leader"
        return {}

    def cmd_gOpen(self, args):
        self.guild["open"] = bool(args.get("open"))
        return {}

    def cmd_gMinLevel(self, args):
        self.guild["minLevel"] = number(args.get("level"))
        return {}

    def cmd_gInvite(self, args):
        return {}

    def cmd_gJoin(self, args):
        self.join_own()
        return {}

    def cmd_gInviteYes(self, args):
        self.join_own()
        return self.cmd_gInviteNo(args)

    def cmd_gInviteNo(self, args):
        self.invites[:] = [i for i in self.invites if i.get("guild") != args.get("guild")]
        return {}

    def cmd_gApply(self, args):
        if args.get("guild") not in self.applied:
            self.applied.append(args.get("guild"))
        return {}

    def cmd_gCancel(self, args):
        if args.get("guild") in self.applied:
            self.applied.remove(args.get("guild"))
        return {}

    cmd_gApplyCancel = cmd_gCancel

    def cmd_gLeave(self, args):
        self.members[:] = [m for m in self.members if m["hero"] != self.hero["key"]]
        return {}

    def cmd_gDisband(self, args):
        if args.get("name") != self.guild["name"]:
            raise GameError("Название не совпадает")
        self.members.clear()
        self.requests.clear()
        return {}

    def cmd_gRename(self, args):
        name, tag = str(args.get("name", "")).strip(), str(args.get("tag", "")).strip()
        if not name or not tag:
            raise GameError("Укажи название и тег")
        self.guild.update(name=name, tag=tag, renameAt=iso(30))
        return {}

    def cmd_gNotice(self, args):
        self.guild["notice"] = str(args.get("text", ""))[:500]
        return {}

    def cmd_gProfile(self, args):
        self.guild["descr"] = str(args.get("descr", ""))[:500]
        if args.get("emblem"):
            self.guild["emblem"] = args["emblem"]
        return {}

    def cmd_gRole(self, args):
        if args.get("role") not in ROLES:
            raise GameError("Неизвестная роль")
        self.member(args.get("hero"))["role"] = args["role"]
        return {}

    def cmd_gTransfer(self, args):
        heir = self.member(args.get("hero"))
        self.member(self.hero["key"])["role"] = "lead"
        heir["role"] = "leader"
        self.guild["leader"] = heir["nick"]
        return {}

    def cmd_gKick(self, args):
        if args.get("hero") == self.hero["key"]:
            raise GameError("Нельзя исключить себя")
        self.members.remove(self.member(args.get("hero")))
        return {}

    def handle_requests(self, chosen, accept):
        for request in chosen:
            self.requests.remove(request)
            if accept:
                fields = {k: request[k] for k in ("hero", "nick", "cls", "level", "power")}
                self.members.append({**fields, "role": "novice", "online": False, "joined": iso()})
                self.players[request["hero"]] = {
                    "key": request["hero"],
                    **{k: request[k] for k in ("nick", "cls", "level", "power")},
                }
        return {"n": len(chosen)}

    def cmd_gAccept(self, args):
        return self.handle_requests(
            [r for r in self.requests if r["hero"] == args.get("hero")], True)

    def cmd_gDecline(self, args):
        return self.handle_requests(
            [r for r in self.requests if r["hero"] == args.get("hero")], False)

    def cmd_gAcceptAll(self, args):
        return self.handle_requests(list(self.requests), True)

    def cmd_gDeclineAll(self, args):
        return self.handle_requests(list(self.requests), False)

    # group

    def group_view(self):
        members = [
            {"hero": m["key"], "nick": m["nick"], "level": m["level"], "cls": m["cls"],
             "look": None, "here": True}
            for m in self.team(self.squad)
        ]
        return {"g": self.data["squad"]["id"], "me": self.hero["key"], "lead": self.squad[0],
                "members": members, "pl": self.place(), "mv": 0, "inv": []}

    def group_changed(self):
        self.outbox.append((None, {"k": "grp"}))
        return {}

    def cmd_group_invite(self, args):
        key = args.get("hero", args.get("acc"))
        if key not in self.players:
            raise GameError("Игрок не найден")
        if key not in self.squad:
            if len(self.squad) >= 5:
                raise GameError("Группа заполнена")
            self.squad.append(key)
        return self.group_changed()

    def cmd_group_yes(self, args):
        return self.group_changed()

    cmd_group_no = cmd_group_yes

    def cmd_group_leave(self, args):
        self.cmd_arena_leave(args)
        return self.group_changed()

    def cmd_group_lead(self, args):
        key = args.get("key")
        self.squad.remove(key)
        self.squad.insert(0, key)
        return self.group_changed()

    def cmd_group_kick(self, args):
        self.cmd_arena_kick(args)
        return self.group_changed()

    # -- HTTP -----------------------------------------------------------------

    def get(self, path, query):
        """Answer an API GET (path without the /api/next prefix): (status, payload)."""
        def param(name, default=""):
            return query.get(name, [default])[0]

        with self.lock:
            try:
                return 200, deepcopy(self.route(path, query, param))
            except GameError as error:
                return error.status, {"ok": False, "error": str(error)}

    def route(self, path, query, param):
        hero = self.hero
        if path == "/api/me":
            return self.me()
        if path.startswith("/api/channels/"):
            channel = self.channels.get(path.rsplit("/", 1)[-1])
            if channel is None:
                raise GameError("Канал не найден", 404)
            return {"channel": channel}
        if path == "/api/top-channels":
            return {"channels": list(self.channels.values())}
        if path == "/api/channels":
            return response({"channels": [
                {"login": login, "displayName": c["displayName"], "style": c["style"],
                 "heroes": c.get("heroes", 0)}
                for login, c in self.channels.items()
                if param("q").casefold() in login.casefold()
            ], "next": None})

        if path == "/api/w/hero/view":
            return response(self.hero_view())
        if path == "/api/w/hero/bag":
            return response(self.bag_view())
        if path == "/api/w/hero/store":
            return response(self.store_view())
        if path == "/api/w/hero/info":
            every = self.bag["items"] + self.store["items"] + self.store["ores"]
            item = next((i for i in every if str(i["id"]) == param("id")), None)
            if item is None:
                raise GameError("Предмет не найден")
            return response({"item": item})
        if path == "/api/w/hero/skills":
            return response({
                "cls": hero["cls"], "heroCls": hero["cls"], "level": hero["level"],
                "points": 1, "free": hero["skFree"], "steps": {}, "eq": {"ab": None, "ult": None},
                "sets": [None, None, None], "si": 0,
                "tokens": {"n": hero["tokens"], "got": hero["tokens"], "cap": 130}, "reset": 0,
            })
        if path == "/api/hero/journal":
            if param("shop"):
                return response({"rows": [], "next": None})
            wanted = param("kind")
            rows = [r for r in self.journal if wanted in ("", "all", r["kind"])]
            return response({"rows": rows[:100], "more": False, "next": None})
        if path == "/api/hero/ach":
            return response({"got": {}, "level": hero["level"], "rar": 0, "inGuild": True,
                             "arenaWins": self.arena["me"]["today"]["wins"], "title": None,
                             "seenAt": 0, "pins": [], "own": []})

        if path == "/api/game/fish":
            return response(self.fish_view())
        if path == "/api/mini":
            return response(self.mini_view())

        if path == "/api/post/count":
            return response({"unread": sum(self.post_unread().values()), "level": hero["level"]})
        if path == "/api/post":
            return response(self.post_view(param("tab")))

        if path == "/api/auction":
            return response(self.auction_view(query))
        if path == "/api/auction/lot":
            return response(self.lot_view(query))

        if path == "/api/group":
            return response(self.group_view())
        if path == "/api/arena":
            return response(self.arena_view())
        if path == "/api/arena/week":
            return response(self.arena_week())
        if path == "/api/arena/invite":
            return response(self.arena_invite(param("q")))
        if path == "/api/arena/log":
            return response(self.data["arenaLog"])
        if path == "/api/arena/report":
            # Read by the client without the usual data envelope.
            with suppress(ValueError):
                report = self.arena_reports.get(int(param("id")))
                if report:
                    return report
            raise GameError("Отчёт не найден", 404)

        if path == "/api/guild":
            return response(self.guild_view())
        if path == "/api/guild/members":
            return response({"guild": self.guild_full(), "members": self.members,
                             "rows": self.members})
        if path == "/api/guild/requests":
            return response({"list": self.requests, "rows": self.requests,
                             "requests": self.requests})
        if path == "/api/guild/log":
            return response(self.data["guildLog"])
        if path == "/api/guilds":
            every = [self.guild_full(), *self.data["otherGuilds"]]
            found = [g for g in every if param("q").casefold() in g["name"].casefold()]
            return response({"guilds": found, "rows": found, "more": False})

        if path == "/api/friends":
            return response(self.friends)
        if path.startswith("/api/chat/"):
            empty = {
                "/api/chat/who": {"users": []}, "/api/chat/cmods": {"mods": []},
                "/api/chat/room/members": {"members": []},
                "/api/chat/reports": {"rows": [], "more": False},
                "/api/chat/dms": {"rows": [], "more": False},
            }
            if path in empty:
                return response(empty[path])

        if path == "/api/news" or path.startswith("/api/news/"):
            return response(self.news_view(path, param("tag")))
        raise GameError("Not found", 404)

    def news_view(self, path, tag):
        parts = path.split("/")[3:]
        if not parts:
            items = [{k: n[k] for k in ("id", "title", "tags", "at", "likes", "comments")}
                     for n in self.news if not tag or tag in n["tags"]]
            return {"items": items, "more": False}
        if parts == ["mine"]:
            return {"likes": sorted(self.liked), "clikes": [], "mute": None, "reply": 0}
        if parts[-1] in ("comments", "replies"):
            return {"items": [], "more": False, "total": 0}
        for item in self.news:
            if str(item["id"]) == parts[0] and len(parts) == 1:
                return {**item, "media": [], "commentsOn": False, "comments1": [], "cmore": False}
        raise GameError("Новость не найдена", 404)

    def post(self, path, body):
        """Answer an API POST other than commands: (status, payload)."""
        with self.lock:
            if path.startswith("/api/game/"):
                return self.travel(path)
            if path == "/api/friends":
                self.change_friends(body.get("acc"), body.get("action"))
            parts = path.split("/")
            if len(parts) == 4 and parts[2] == "news" and body.get("action", "like") == "like":
                with suppress(ValueError):
                    self.liked ^= {int(parts[3])}
            return 200, {"ok": True}

    def travel(self, path):
        """Both emulated cities are linked: walking or crossing switches between them."""
        if path != "/api/game/cross/leave":
            city = "edge" if self.hero["pl"]["t"] == "camp" else "camp"
            x, y = ARRIVAL[city]
            self.hero["pl"] = {"t": city, "x": x, "y": y}
        self.leave_rooms()
        return 200, response({"place": self.place()})

    def change_friends(self, acc, action):
        lists = [self.friends[name] for name in ("friends", "incoming", "outgoing")]
        friends, incoming, outgoing = lists
        found = next((f for f in incoming if f["acc"] == acc), None)
        if action in ("remove", "delete", "decline", "cancel"):
            for entries in lists:
                entries[:] = [f for f in entries if f["acc"] != acc]
        elif found:
            incoming.remove(found)
            friends.append({"acc": acc, "nick": found["nick"], "seen": iso(), "on": None,
                            "gift": False})
        elif acc in self.players and not any(f["acc"] == acc for f in friends + outgoing):
            outgoing.append({"acc": acc, "nick": self.players[acc]["nick"], "at": iso()})

    # -- live connection ------------------------------------------------------

    def flush(self):
        """Hand queued frames to the transport."""
        with self.lock:
            frames, self.outbox = self.outbox, []
        self.deliver(frames)

    def deliver(self, frames):
        """Replaced by the transport."""

    def live(self, message, subscriptions):
        """Frames answering one client message on a live connection."""
        if not isinstance(message, dict):
            return []
        with self.lock:
            try:
                return deepcopy(self.live_frames(message, subscriptions))
            except (GameError, KeyError, TypeError, ValueError, AttributeError, IndexError):
                return []

    def live_frames(self, message, subscriptions):
        kind = message.get("t")
        room = message.get("room")
        key = self.hero["key"]
        if kind == "town" and message.get("place") == "tavern":
            subscriptions.add(TAVERN_SCENE)
            return [{"k": "tf", "d": [[key, *TAVERN_SPAWN]], "me": key,
                     "now": self.town_now(message.get("ch")), "sp": SPACE, "mode": "offline",
                     "tavern": self.hero["tv"]["n"], "cnt": []}]
        if kind == "town" or kind == "leave":
            subscriptions.discard(TAVERN_SCENE)
        # Districts and the mine send the same request with "place" and are not emulated.
        if kind == "town" and "place" not in message:
            return [{"k": "tf", "d": [[key, self.hero["pl"]["x"], self.hero["pl"]["y"]]],
                     "me": key, "now": self.town_now(message.get("ch"))}]
        if kind == "go":
            path = message.get("path")
            x, y = path[-1]
            # Steps inside the tavern must not move the hero around the city.
            if not (self.in_tavern and TAVERN_SCENE in subscriptions):
                self.hero["pl"].update(x=int(x), y=int(y))
                self.leave_rooms()
            return [{"k": "td", "d": [[key, "go", path, self.town_now(message.get("ch"))]]}]
        if kind == "cmd":
            status, payload = self.command(message.get("cmd"), message.get("args"), message.get("req"))
            reply = {"k": "re", "req": message.get("req"), **payload}
            if status != 200:
                reply["status"] = status
            return [reply]
        if kind == "sub" and message.get("obj") == "mine":
            frame = self.mine_floor(message.get("m"), message.get("fl"))
            subscriptions.add(("mine", frame["key"]))
            return [frame]
        if kind == "unsub":
            if message.get("obj") == "mine":
                self.in_mine = False
            wanted = message.get("key")
            subscriptions.difference_update(
                {s for s in subscriptions
                 if s[0] == "mine" and (message.get("obj") == "mine" or s[1] == wanted)})
            return []
        if kind in ("lot", "unlot"):
            lot = message.get("key", message.get("lot"))
            if kind == "unlot":
                subscriptions.discard(("lot", lot))
                return []
            subscriptions.add(("lot", lot))
            return [self.lot_frame(lot)]
        if kind == "chat":
            return [{
                "k": "ci",
                "me": {"acc": key, "nick": self.hero["nick"], "lvl": self.hero["level"]},
                "rooms": [{"own": False, **r} for r in self.data["chatRooms"]],
                "roles": [], "mods": dict.fromkeys("wtcdpg", True), "blocks": [], "u": {},
                "ch": {"id": self.home, "own": True}, "more": False, "last": {}, "rp": 0,
                "fr": len(self.friends["incoming"]), "frg": 0,
            }]
        if kind in ("copen", "cmore") and room in self.chat:
            messages = self.chat[room] if kind == "copen" else []
            return [{"k": "cf" if kind == "copen" else "cp", "room": room, "msgs": messages,
                     "more": False}]
        if kind == "csay":
            text = message.get("text")
            if room not in self.chat or not isinstance(text, str) or not text.strip():
                return [{"k": "cno", "req": message.get("req"), "error": "Сообщение не отправлено"}]
            self.chat_seq += 1
            said = {"id": self.chat_seq, "a": key, "n": self.hero["nick"], "l": self.hero["level"],
                    "t": text[:500], "at": now_ms()}
            self.chat[room] = [*self.chat[room], said][-100:]
            self.outbox.append((None, {"k": "cm", "room": room, "d": [said]}))
            return [{"k": "cok", "req": message.get("req")}]
        if kind == "cnc":
            return [{"k": "cnc", "nc": message.get("nc"), "req": message.get("req")}]
        return []
