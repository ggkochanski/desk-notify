#!/usr/bin/env python3
"""desk-notify: forward selected XFCE desktop notifications to a tablet display.

Pieces:
  * D-Bus monitor (session bus) that sees every org.freedesktop.Notifications.Notify call
  * whitelist filter (config.toml [[app]] rules)
  * optional muting of whitelisted apps in xfce4-notifyd while a tablet is connected
  * Fully Kiosk Browser REST calls to wake / sleep the tablet screen
  * tiny HTTP + WebSocket server (stdlib only) serving the tablet UI
  * tablet -> PC actions: raise the app window with wmctrl

Only dependencies: python3 (>=3.11), python3-dbus, python3-gi (all preinstalled on Debian/XFCE).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import html
import json
import os
import logging
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

log = logging.getLogger("desk-notify")
HERE = Path(__file__).resolve().parent
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BOOT_ID = format(int(time.time() * 1000), "x")[-7:]

DEFAULT_CONFIG = {
    "server": {"host": "0.0.0.0", "port": 8765, "token": ""},
    "fully": {
        "enabled": False,
        "url": "http://192.168.1.50:2323",
        "password": "",
        "wake_cmds": ["screenOn", "toForeground"],
        "sleep_cmds": ["screenOff"],
        "off_delay": 5,
    },
    "behaviour": {
        "unmute_after_disconnect": 120,  # s without tablet before notifications go back to PC
        "max_items": 200,
        "max_age": 7200,  # s; unread notifications older than this are dropped
        "dedupe_window": 2.0,  # s; identical notifications in this window are ignored
    },
    "display": {
        "seconds_per_message": 8,
        "scroll_start_delay": 3,
        "scroll_speed": 40,  # px / s
        "end_pause": 2.5,
        "tile_ttl": 7200,  # s; read, unpinned tiles disappear after this
        "resume_after": 15,  # s after manual scrolling before auto mode jumps to the next unread tile
        "screen_idle": 60,  # s; clock shown untouched this long -> screen off again (after a manual wake)
    },
    "slack": {"tokens": [], "channels": {}, "users": {}, "colors": {}},
    "app": [],
}


# --------------------------------------------------------------------------- config

def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path | None) -> tuple[dict, Path | None]:
    candidates = [path] if path else [
        Path.home() / ".config/desk-notify/config.toml",
        HERE / "config.toml",
    ]
    for p in candidates:
        if p and p.is_file():
            with p.open("rb") as f:
                return deep_merge(DEFAULT_CONFIG, tomllib.load(f)), p
    if path:
        sys.exit(f"config not found: {path}")
    return DEFAULT_CONFIG, None


class AppRule:
    def __init__(self, d: dict):
        self.names: list[str] = list(d.get("match", []))
        self.match = {m.lower() for m in self.names}
        self.label: str = d.get("label") or (self.names[0] if self.names else "?")
        self.color: str = d.get("color", "#00c8ff")
        self.wm_class: str = d.get("wm_class", "")
        self.window_title: str = d.get("window_title", "")
        self.focus_cmd: list[str] = list(d.get("focus_cmd", []))
        self.mute_on_pc: bool = bool(d.get("mute_on_pc", False))
        self.deep_link: str = d.get("deep_link", "")  # "slack" -> open the conversation via slack:// link


    def matches(self, app_name: str, desktop_entry: str) -> bool:
        return app_name.lower() in self.match or (bool(desktop_entry) and desktop_entry.lower() in self.match)


# --------------------------------------------------------------------------- helpers

_BR_RE = re.compile(r"<br\s*/?>", re.I)
_TAG_RE = re.compile(r"</?[a-zA-Z][^<>]*>")
# Slack mrkdwn: <url|text>, <url>, <@U123>, <!subteam^ID|@group>, <#C123|channel>
_SLACK_LINK_RE = re.compile(r"<((?:https?|mailto):[^|>\s]+)(?:\|([^>]*))?>")
_SLACK_REF_RE = re.compile(r"<[!#@][^|>]*\|([^>]*)>")
_SLACK_USER_RE = re.compile(r"<@[A-Z0-9]+>")


def clean_markup(s: str) -> str:
    s = _SLACK_LINK_RE.sub(lambda m: m.group(2) or m.group(1).removeprefix("mailto:"), s)
    s = _SLACK_REF_RE.sub(lambda m: m.group(1), s)
    s = _SLACK_USER_RE.sub("@…", s)
    s = _BR_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    return html.unescape(s).strip()


class Muter:
    """Mutes apps in xfce4-notifyd (/applications/muted_applications) and restores them later."""

    CH, PROP = "xfce4-notifyd", "/applications/muted_applications"

    def __init__(self, names: list[str]):
        self.names = names
        self.added: list[str] = []
        self.active = False

    def _get(self) -> list[str]:
        r = subprocess.run(["xfconf-query", "-c", self.CH, "-p", self.PROP], capture_output=True, text=True)
        if r.returncode != 0:
            return []
        lines = r.stdout.splitlines()
        if lines and lines[0].startswith("Value is an array"):
            return [line for line in lines[2:] if line]
        return [line for line in lines if line]

    def _set(self, items: list[str]) -> None:
        if not items:
            subprocess.run(["xfconf-query", "-c", self.CH, "-p", self.PROP, "-r"], capture_output=True)
            return
        cmd = ["xfconf-query", "-c", self.CH, "-p", self.PROP, "-n", "--force-array"]
        for i in items:
            cmd += ["-t", "string", "-s", i]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("xfconf-query failed: %s", r.stderr.strip())

    def mute(self) -> None:
        if self.active or not self.names or not shutil.which("xfconf-query"):
            return
        cur = self._get()
        self.added = [n for n in self.names if n not in cur]
        if self.added:
            self._set(cur + self.added)
        self.active = True
        log.info("muted on PC: %s", ", ".join(self.names))

    def unmute(self) -> None:
        if not self.active:
            return
        cur = self._get()
        self._set([c for c in cur if c not in self.added])
        self.active = False
        self.added = []
        log.info("notifications back on PC")


class Fully:
    """Fully Kiosk Browser remote admin REST API (Settings > Remote Administration)."""

    def __init__(self, c: dict):
        self.enabled = bool(c.get("enabled"))
        self.base = str(c.get("url", "")).rstrip("/")
        self.port = urllib.parse.urlsplit(self.base).port or 2323
        self.password = str(c.get("password", ""))
        self.wake_cmds = list(c.get("wake_cmds", []))
        self.sleep_cmds = list(c.get("sleep_cmds", []))
        self.wake_retry = float(c.get("wake_retry", 60))
        self.gen = 0  # bumped on every wake/sleep; a retry loop stops when it is no longer the latest request

    def _get(self, cmd: str, quiet: bool = False) -> bool:
        q = urllib.parse.urlencode({"cmd": cmd, "password": self.password, "type": "json"})
        try:
            with urllib.request.urlopen(f"{self.base}/?{q}", timeout=5) as r:
                log.debug("fully %s -> %s", cmd, r.read(200))
            return True
        except Exception as e:  # noqa: BLE001 - tablet offline is normal
            (log.debug if quiet else log.warning)("fully %s failed: %s", cmd, e)
            return False

    def probe(self, host: str) -> bool:
        """Follow the tablet to a new IP (DHCP / random Wi-Fi MAC): use host if Fully answers there."""
        base = f"http://{host}:{self.port}"
        if not self.enabled or base == self.base:
            return False
        q = urllib.parse.urlencode({"cmd": "deviceInfo", "password": self.password, "type": "json"})
        try:
            with urllib.request.urlopen(f"{base}/?{q}", timeout=5) as r:
                if json.loads(r.read()).get("status") == "Error":  # e.g. wrong password -> not our tablet
                    return False
        except Exception:  # noqa: BLE001 - not a Fully tablet (e.g. a desktop browser)
            return False
        log.info("Fully Kiosk found at %s (was %s)", base, self.base)
        self.base = base
        return True

    async def wake(self) -> bool:
        """Returns True when the screen was dark (or its state unknown) and has been woken up.

        With the screen off, Android often puts Wi-Fi to sleep, so the tablet may answer only after
        several attempts; keep trying for wake_retry seconds unless a newer wake/sleep supersedes this one."""
        if not self.enabled:
            return False
        self.gen += 1
        gen, deadline = self.gen, time.monotonic() + self.wake_retry
        if await asyncio.to_thread(self._is_dark) is False:
            return False
        for c in self.wake_cmds:
            while not await asyncio.to_thread(self._get, c, True):
                if gen != self.gen:
                    return False
                if time.monotonic() > deadline:
                    log.warning("fully %s: tablet unreachable for %.0fs", c, self.wake_retry)
                    return False
                await asyncio.sleep(2)
        return gen == self.gen

    def _is_dark(self) -> bool | None:
        """True when the screen is off or the screensaver runs, None when the tablet does not answer."""
        q = urllib.parse.urlencode({"cmd": "deviceInfo", "password": self.password, "type": "json"})
        try:
            with urllib.request.urlopen(f"{self.base}/?{q}", timeout=5) as r:
                d = json.loads(r.read())
            return bool(d.get("isInScreensaver")) or d.get("screenOn") is False
        except Exception:  # noqa: BLE001
            return None

    async def sleep(self) -> None:
        if not self.enabled:
            return
        self.gen += 1
        if await asyncio.to_thread(self._is_dark) is True:
            log.debug("fully: screen already dark")
            return
        for c in self.sleep_cmds:
            await asyncio.to_thread(self._get, c)


# --------------------------------------------------------------------------- Slack deep links

class SlackResolver:
    """Maps a Slack notification summary to a slack:// deep link.

    Summaries look like "[workspace] in #channel", "[workspace] in private-group", "[workspace] from Person";
    signed in to a single workspace, Slack writes "New message in #channel" / "New message from Person" instead.
    Sources, in order:
      * static maps from config: [slack.channels] name -> channel link/ID, [slack.users] name -> member link/ID
      * optional Slack Web API with a *user* token (xoxp-...) per workspace,
        scopes: channels:read groups:read im:read mpim:read users:read
    Team IDs come from the link domain / summary workspace via Slack desktop's root-state.json.
    """

    SUMMARY_RE = re.compile(r"^(?:\[(?P<ws>[^\]]+)\]|New message) (?P<kind>in|from) (?P<name>.+)$")
    RELOAD_MIN_INTERVAL = 120  # s; reload channel/user lists on a miss at most this often

    LINK_RE = re.compile(r"https?://(?P<domain>[\w-]+)\.slack\.com/(?:archives|team|client/[A-Z0-9]+)/(?P<id>[A-Z0-9]+)")
    ROOT_STATE = Path.home() / ".config/Slack/storage/root-state.json"

    def __init__(self, tokens: list[str], channels: dict | None = None, users: dict | None = None):
        self.ws = [{"token": t, "team_id": "", "keys": set(), "channels": {}, "users": {}, "loaded": 0.0}
                   for t in tokens if t]
        self.static_channels = {str(k).lstrip("#").lower(): str(v) for k, v in (channels or {}).items()}
        self.static_users = {str(k).lower(): str(v) for k, v in (users or {}).items()}
        self.lock = threading.Lock()
        self._teams: dict[str, str] | None = None

    def __bool__(self) -> bool:
        return bool(self.ws or self.static_channels or self.static_users)

    def team_id(self, key: str) -> str | None:
        """Workspace domain or name (e.g. 'my-workspace') -> team ID, from the Slack desktop app's state."""
        if self._teams is None:
            self._teams = {}
            try:
                for t in json.loads(self.ROOT_STATE.read_text()).get("workspaces", {}).values():
                    for k in (t.get("domain"), t.get("name")):
                        if k:
                            self._teams.setdefault(k.lower(), t["id"])
            except Exception as e:  # noqa: BLE001
                log.warning("cannot read %s: %s", self.ROOT_STATE, e)
        for w in self.ws:  # teams learned via API
            for k in w["keys"]:
                self._teams.setdefault(k, w["team_id"])
        if not key:  # summary without "[workspace]": only unambiguous when a single workspace is known
            teams = set(self._teams.values())
            return teams.pop() if len(teams) == 1 else None
        return self._teams.get(key.lower())

    def _static_link(self, value: str, ws_key: str, kind: str) -> str | None:
        m = self.LINK_RE.search(value)
        domain, obj_id = (m["domain"], m["id"]) if m else (ws_key, value.strip())
        team = self.team_id(domain) or self.team_id(ws_key)
        if not team or not re.fullmatch(r"[A-Z0-9]+", obj_id):
            log.warning("slack: bad mapping %r (team for %r not found or invalid ID)", value, domain)
            return None
        return f"slack://{kind}?team={team}&id={obj_id}"

    @staticmethod
    def _api(token: str, method: str, **params) -> dict:
        url = f"https://slack.com/api/{method}?{urllib.parse.urlencode(params)}"
        for _ in range(3):
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(int(e.headers.get("Retry-After", "3")))
                    continue
                raise
            if not data.get("ok"):
                raise RuntimeError(f"slack {method}: {data.get('error')}")
            return data
        raise RuntimeError(f"slack {method}: rate limited")

    def _paged(self, token: str, method: str, key: str, **params):
        cursor = ""
        while True:
            data = self._api(token, method, limit=1000, cursor=cursor, **params) if cursor else \
                self._api(token, method, limit=1000, **params)
            yield from data.get(key, [])
            cursor = (data.get("response_metadata") or {}).get("next_cursor", "")
            if not cursor:
                return

    def _load(self, w: dict) -> None:
        t0 = time.monotonic()
        if not w["team_id"]:
            a = self._api(w["token"], "auth.test")
            w["team_id"] = a["team_id"]
            domain = urllib.parse.urlsplit(a.get("url", "")).hostname or ""
            w["keys"] = {k.lower() for k in (a.get("team", ""), domain.split(".")[0]) if k}
        channels = {}
        for c in self._paged(w["token"], "users.conversations", "channels",
                             types="public_channel,private_channel,mpim", exclude_archived="true"):
            if c.get("name"):
                channels[c["name"].lower()] = c["id"]
        users = {}
        for u in self._paged(w["token"], "users.list", "members"):
            if u.get("deleted"):
                continue
            prof = u.get("profile") or {}
            for name in (u.get("name"), u.get("real_name"), prof.get("real_name"), prof.get("display_name")):
                if name:
                    users.setdefault(name.lower(), u["id"])
        w["channels"], w["users"], w["loaded"] = channels, users, time.monotonic()
        log.info("slack %s (%s): %d channels, %d users loaded in %.1fs", "/".join(sorted(w["keys"])),
                 w["team_id"], len(channels), len(users), time.monotonic() - t0)

    def preload(self) -> None:
        for w in self.ws:
            try:
                with self.lock:
                    self._load(w)
            except Exception as e:  # noqa: BLE001
                log.warning("slack preload failed: %s", e)

    def resolve(self, summary: str) -> tuple[str | None, str | None]:
        """-> (deep link, None) | (None, error message) | (None, None) when the summary is not a Slack conversation."""
        m = self.SUMMARY_RE.match(summary.strip())
        if not m:
            return None, None
        ws_key, kind, name = (m["ws"] or "").lower(), m["kind"], m["name"].strip().lstrip("#").lower()
        static = (self.static_channels if kind == "in" else self.static_users).get(name)
        if static:
            link = self._static_link(static, ws_key, "channel" if kind == "in" else "user")
            return (link, None) if link else (None, f"invalid mapping for {m['name'].strip()}")
        cands = [w for w in self.ws if ws_key in w["keys"]] or (self.ws if len(self.ws) == 1 else [])
        for w in cands:
            with self.lock:
                for attempt in range(2):
                    if kind == "in" and name in w["channels"]:
                        return f"slack://channel?team={w['team_id']}&id={w['channels'][name]}", None
                    if kind == "from" and name in w["users"]:
                        return f"slack://user?team={w['team_id']}&id={w['users'][name]}", None
                    if attempt or time.monotonic() - w["loaded"] < self.RELOAD_MIN_INTERVAL:
                        break
                    try:
                        self._load(w)  # new channel / user since last load
                    except Exception as e:  # noqa: BLE001
                        log.warning("slack reload failed: %s", e)
                        break
        log.info("slack: no mapping for %r - add it to [slack.%s] in config", summary,
                 "channels" if kind == "in" else "users")
        if kind == "in":
            return None, f"channel not found: #{m['name'].strip().lstrip('#')}"
        return None, f"user not found: {m['name'].strip()}"


# --------------------------------------------------------------------------- D-Bus

NOTIFY_RULE = "type='method_call',interface='org.freedesktop.Notifications',member='Notify'"


def start_dbus_monitor(callback) -> None:
    """Run a GLib loop in a daemon thread; callback(dict) is called from that thread."""
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    ready = threading.Event()
    err: list[BaseException] = []

    def run() -> None:
        try:
            DBusGMainLoop(set_as_default=True)
            bus = dbus.SessionBus(private=True)
            bus.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus.Monitoring",
                              "BecomeMonitor", "asu", ([NOTIFY_RULE], dbus.UInt32(0)))

            def on_message(_conn, msg):
                if msg.get_member() != "Notify" or msg.get_interface() != "org.freedesktop.Notifications":
                    return
                a = msg.get_args_list()
                if len(a) < 7:
                    return
                hints = a[6] or {}
                try:
                    callback({
                        "app_name": str(a[0]),
                        "replaces_id": int(a[1]),
                        "icon": str(a[2]),
                        "summary": str(a[3]),
                        "body": str(a[4]),
                        "desktop_entry": str(hints.get("desktop-entry", "")),
                        "urgency": int(hints.get("urgency", 1)),
                    })
                except Exception:  # noqa: BLE001
                    log.exception("notification callback failed")

            bus.add_message_filter(on_message)
        except BaseException as e:  # noqa: BLE001
            err.append(e)
            ready.set()
            return
        ready.set()
        GLib.MainLoop().run()

    threading.Thread(target=run, name="dbus", daemon=True).start()
    ready.wait(10)
    if err:
        raise RuntimeError(f"cannot monitor D-Bus: {err[0]}")


# --------------------------------------------------------------------------- WebSocket (RFC 6455, minimal)

class WsClosed(Exception):
    pass


def ws_frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    if n < 126:
        hdr = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        hdr = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        hdr = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    return hdr + payload


async def ws_read_message(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> str:
    buf = b""
    while True:
        b1, b2 = await reader.readexactly(2)
        fin, opcode = b1 & 0x80, b1 & 0x0F
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", await reader.readexactly(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", await reader.readexactly(8))[0]
        if n > 1 << 20:
            raise WsClosed("frame too large")
        mask = await reader.readexactly(4) if b2 & 0x80 else b""
        data = await reader.readexactly(n)
        if mask:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        if opcode == 0x8:  # close
            writer.write(ws_frame(0x8, data[:2]))
            raise WsClosed("closed by peer")
        if opcode == 0x9:  # ping
            writer.write(ws_frame(0xA, data))
            continue
        if opcode == 0xA:  # pong
            continue
        buf += data
        if fin:
            return buf.decode("utf-8", "replace")


class Client:
    def __init__(self, writer: asyncio.StreamWriter, peer: str):
        self.writer = writer
        self.peer = peer
        self.last_seen = time.monotonic()

    def send(self, obj: dict) -> None:
        try:
            self.writer.write(ws_frame(0x1, json.dumps(obj, ensure_ascii=False).encode()))
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- hub

class Hub:
    def __init__(self, cfg: dict, discover: bool = False):
        self.cfg = cfg
        self.discover = discover
        self.rules = [AppRule(a) for a in cfg["app"]]
        self.beh = cfg["behaviour"]
        self.fully = Fully(cfg["fully"])
        self.slack = SlackResolver(list(cfg["slack"].get("tokens", [])), cfg["slack"].get("channels"),
                                   cfg["slack"].get("users"))
        self.muter = Muter([n for r in self.rules if r.mute_on_pc for n in r.names])
        self.clients: set[Client] = set()
        self.items: OrderedDict[str, dict] = OrderedDict()
        state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        self.state_file = state_home / "desk-notify/items.json"
        self.legacy_pins_file = state_home / "desk-notify/pinned.json"
        self.notifyd_log = Path.home() / ".cache/xfce4/notifyd/log"
        self.save_handle: asyncio.TimerHandle | None = None
        self.counter = 0
        self.last_sig: tuple | None = None
        self.last_sig_t = 0.0
        self.off_handle: asyncio.TimerHandle | None = None
        self.unmute_handle: asyncio.TimerHandle | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> None:
        t = asyncio.ensure_future(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    # ---- notifications (called from D-Bus thread)
    def on_dbus_notify(self, n: dict) -> None:
        assert self.loop
        self.loop.call_soon_threadsafe(self.handle_notify, n)

    def find_rule(self, app_name: str, desktop_entry: str) -> AppRule | None:
        return next((r for r in self.rules if r.matches(app_name, desktop_entry)), None)

    def handle_notify(self, raw: dict) -> None:
        rule = self.find_rule(raw["app_name"], raw["desktop_entry"])
        if self.discover or log.isEnabledFor(logging.DEBUG):
            print(f"[{'TABLET' if rule else 'pc    '}] app_name={raw['app_name']!r} "
                  f"desktop-entry={raw['desktop_entry']!r} urgency={raw['urgency']} summary={raw['summary']!r}",
                  flush=True)
        if not rule or self.discover:
            return
        summary, body = clean_markup(raw["summary"]), clean_markup(raw["body"])
        sig = (raw["app_name"], summary, body)
        now = time.monotonic()
        if sig == self.last_sig and now - self.last_sig_t < self.beh["dedupe_window"]:
            return
        self.last_sig, self.last_sig_t = sig, now

        n = self.add_item(raw, rule, int(time.time() * 1000), read=False)

        log.info("-> tablet: [%s] %s", rule.label, summary)
        self.cancel_off()
        self.broadcast({"type": "notify", "notification": n})
        self.spawn(self.wake())

    async def wake(self) -> None:
        # the page was hidden behind the screensaver (WebView paused): let it redo scroll + reading timer
        if await self.fully.wake():
            log.info("tablet screen woken up")
            self.broadcast({"type": "woke"})

    def add_item(self, raw: dict, rule: AppRule, ts: int, read: bool) -> dict:
        self.counter += 1
        n = {
            "id": f"{BOOT_ID}-{self.counter}",
            "app": raw["app_name"],
            "label": rule.label,
            "color": rule.color,
            "summary": clean_markup(raw["summary"]),
            "raw_summary": raw["summary"],
            "body": clean_markup(raw["body"]),
            "urgency": raw.get("urgency", 1),
            "ts": ts,
            "read": read,
            "pinned": False,
        }
        self.expire()
        self.items[n["id"]] = n
        while len(self.items) > self.beh["max_items"]:
            oldest = next((k for k, v in self.items.items() if not v["pinned"]), None)
            if oldest is None:
                break
            del self.items[oldest]
        self.mark_dirty()
        return n

    def expire(self) -> None:
        now = time.time() * 1000
        ttl, max_age = self.cfg["display"]["tile_ttl"] * 1000, self.beh["max_age"] * 1000
        for k in [k for k, v in self.items.items()
                  if not v["pinned"] and ((v["read"] and now - v["ts"] > ttl) or now - v["ts"] > max_age)]:
            del self.items[k]
            self.mark_dirty()

    def has_unread(self) -> bool:
        return any(not v["read"] for v in self.items.values())

    # ---- persistence
    def load_state(self) -> None:
        """Restore the tile list and import notifications that arrived while we were not running."""
        saved_at = None
        try:
            d = json.loads(self.state_file.read_text())
            saved_at = d.get("saved_at")
            for n in d.get("items", []):
                self.items[n["id"]] = n
        except FileNotFoundError:
            try:  # older versions stored only pins
                for n in json.loads(self.legacy_pins_file.read_text()):
                    n.update(read=True, pinned=True)
                    self.items[n["id"]] = n
            except FileNotFoundError:
                pass
        except Exception as e:  # noqa: BLE001
            log.warning("cannot load %s: %s", self.state_file, e)
        restored = len(self.items)
        since = saved_at or int(time.time() * 1000) - self.cfg["display"]["tile_ttl"] * 1000
        imported = self.import_notifyd_log(since)
        self.expire()
        log.info("state: %d tile(s) restored, %d imported from xfce4-notifyd log, %d kept",
                 restored, imported, len(self.items))

    def import_notifyd_log(self, since_ms: int) -> int:
        """xfce4-notifyd logs every notification (keyfile format); pick up the ones we missed, as read."""
        try:
            text = self.notifyd_log.read_text(errors="replace")
        except OSError:
            return 0
        entries: list[dict] = []
        cur: dict | None = None
        unescape = {"n": "\n", "t": "\t", "s": " ", "r": "\r", "\\": "\\"}
        for line in text.splitlines():
            if line.startswith("[") and line.endswith("]"):
                try:
                    ts = int(datetime.fromisoformat(line[1:-1]).timestamp() * 1000)
                except ValueError:
                    cur = None
                    continue
                cur = {"ts": ts, "app_name": "", "summary": "", "body": ""} if ts > since_ms else None
                if cur:
                    entries.append(cur)
            elif cur is not None and "=" in line:
                k, v = line.split("=", 1)
                cur[k] = re.sub(r"\\(.)", lambda m: unescape.get(m.group(1), m.group(1)), v)
        count = 0
        for e in entries:
            rule = self.find_rule(e["app_name"], "")
            if rule:
                self.add_item(e, rule, e["ts"], read=True)
                count += 1
        return count

    def mark_dirty(self) -> None:
        if self.loop and not self.save_handle:
            self.save_handle = self.loop.call_later(1.0, self.save_state)

    def save_state(self) -> None:
        self.save_handle = None
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"saved_at": int(time.time() * 1000), "items": list(self.items.values())},
                                      ensure_ascii=False))
            tmp.replace(self.state_file)
        except Exception as e:  # noqa: BLE001
            log.warning("cannot save %s: %s", self.state_file, e)

    def broadcast(self, obj: dict, exclude: Client | None = None) -> None:
        for c in list(self.clients):
            if c is not exclude:
                c.send(obj)

    # ---- screen sleep
    def cancel_off(self) -> None:
        if self.off_handle:
            self.off_handle.cancel()
            self.off_handle = None

    def schedule_off(self) -> None:
        self.cancel_off()

        def fire() -> None:
            self.off_handle = None
            if not self.has_unread():
                log.info("all read -> tablet screen off")
                self.spawn(self.fully.sleep())

        assert self.loop
        self.off_handle = self.loop.call_later(self.cfg["fully"]["off_delay"], fire)

    # ---- clients
    def client_added(self, c: Client) -> None:
        self.clients.add(c)
        log.info("tablet connected: %s (%d)", c.peer, len(self.clients))
        self.spawn(asyncio.to_thread(self.fully.probe, c.peer.rsplit(":", 1)[0]))
        if self.unmute_handle:
            self.unmute_handle.cancel()
            self.unmute_handle = None
        self.muter.mute()

    def client_removed(self, c: Client) -> None:
        self.clients.discard(c)
        log.info("tablet disconnected: %s (%d)", c.peer, len(self.clients))
        if not self.clients and self.muter.active and not self.unmute_handle:
            assert self.loop
            self.unmute_handle = self.loop.call_later(self.beh["unmute_after_disconnect"], self._unmute_timeout)

    def _unmute_timeout(self) -> None:
        self.unmute_handle = None
        if not self.clients:
            self.muter.unmute()

    def handle_client_msg(self, c: Client, m: dict) -> None:
        t = m.get("type")
        n = self.items.get(str(m.get("id")))
        if t == "hello":
            self.expire()
            c.send({"type": "config", "display": self.cfg["display"], "colors": self.cfg["slack"]["colors"]})
            c.send({"type": "snapshot", "items": list(self.items.values())})
        elif t == "read" and n:
            n["read"] = True
            self.mark_dirty()
            self.broadcast({"type": "update", "notification": n}, exclude=c)
        elif t == "pin" and n:
            n["pinned"] = bool(m.get("pinned"))
            n["read"] = True
            self.mark_dirty()
            self.broadcast({"type": "update", "notification": n}, exclude=c)
        elif t == "delete" and n:
            del self.items[n["id"]]
            if n["pinned"]:
                self.mark_dirty()
            self.broadcast({"type": "remove", "id": n["id"]}, exclude=c)
        elif t == "focus" and n:
            n["read"] = True
            self.mark_dirty()
            self.broadcast({"type": "update", "notification": n}, exclude=c)
            self.spawn(self.focus_app(n, c))
        elif t == "debug":  # diagnostics from the page
            log.info("tablet says: %s", str(m.get("msg"))[:300])
        elif t == "busy":  # user touching the tablet
            self.cancel_off()
        elif t == "idle":
            if not self.has_unread():
                self.schedule_off()

    async def focus_app(self, n: dict, client: Client | None = None) -> None:
        rule = self.find_rule(n["app"], "")
        if not rule:
            return
        if rule.deep_link == "slack" and self.slack:
            link, error = await asyncio.to_thread(self.slack.resolve, n.get("raw_summary") or n["summary"])
            if error and client:
                client.send({"type": "focus_result", "id": n["id"], "ok": False, "error": error})
            if link:
                r = await asyncio.to_thread(subprocess.run, ["xdg-open", link], capture_output=True, text=True)
                log.info("open %s -> rc=%s %s", link, r.returncode, r.stderr.strip())
                await asyncio.sleep(0.3)
        if rule.focus_cmd:
            cmd = rule.focus_cmd
        elif not shutil.which("wmctrl"):
            log.warning("wmctrl not installed (sudo apt install wmctrl) - cannot raise %s", rule.label)
            return
        elif rule.wm_class:
            cmd = ["wmctrl", "-x", "-a", rule.wm_class]
        elif rule.window_title:
            cmd = ["wmctrl", "-a", rule.window_title]
        else:
            log.warning("no wm_class/window_title/focus_cmd for %s", rule.label)
            return
        r = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True)
        log.info("focus %s: %s -> rc=%s %s", rule.label, " ".join(cmd), r.returncode, r.stderr.strip())

    async def heartbeat(self) -> None:
        while True:
            await asyncio.sleep(25)
            now = time.monotonic()
            self.expire()
            for c in list(self.clients):
                if now - c.last_seen > 70:
                    log.info("tablet %s timed out", c.peer)
                    c.writer.close()
                else:
                    c.send({"type": "ping"})

    # ---- HTTP / WS
    async def handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = "%s:%s" % (writer.get_extra_info("peername") or ("?", "?"))[:2]
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            _method, target, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
            url = urllib.parse.urlsplit(target)
            qs = urllib.parse.parse_qs(url.query)
            token = self.cfg["server"]["token"]

            if url.path == "/ws" and headers.get("upgrade", "").lower() == "websocket":
                if token and qs.get("token", [""])[0] != token:
                    self.http(writer, 403, b"forbidden")
                    return
                await self.ws_session(reader, writer, headers, peer)
            elif url.path in ("/", "/index.html"):
                self.http(writer, 200, (HERE / "static/index.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/healthz":
                self.http(writer, 200, json.dumps({"clients": len(self.clients), "items": len(self.items)}).encode(),
                          "application/json")
            else:
                self.http(writer, 404, b"not found")
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, ValueError, WsClosed):
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def http(writer: asyncio.StreamWriter, code: int, body: bytes, ctype: str = "text/plain") -> None:
        reason = {200: "OK", 403: "Forbidden", 404: "Not Found"}.get(code, "")
        writer.write(f"HTTP/1.1 {code} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                     f"Cache-Control: no-cache\r\nConnection: close\r\n\r\n".encode() + body)

    async def ws_session(self, reader, writer, headers: dict, peer: str) -> None:
        key = headers.get("sec-websocket-key", "")
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        await writer.drain()
        c = Client(writer, peer)
        self.client_added(c)
        try:
            while True:
                text = await ws_read_message(reader, writer)
                c.last_seen = time.monotonic()
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self.handle_client_msg(c, msg)
        finally:
            self.client_removed(c)


# --------------------------------------------------------------------------- main

async def amain(args) -> None:
    cfg, cfg_path = load_config(args.config)
    hub = Hub(cfg, discover=args.discover)
    hub.loop = asyncio.get_running_loop()
    if not args.discover:
        hub.load_state()
    log.info("config: %s, %d app rule(s)", cfg_path or "(defaults)", len(hub.rules))

    if hub.slack and not args.discover:
        threading.Thread(target=hub.slack.preload, name="slack-preload", daemon=True).start()
    start_dbus_monitor(hub.on_dbus_notify)
    log.info("listening for notifications on D-Bus")

    if args.discover:
        print("Discover mode: send yourself some notifications (Slack, Discord, notify-send -a NAME ...).\n"
              "Lines marked TABLET match a rule from config. Ctrl+C to stop.\n"
              "Tip: WM_CLASS of a window -> `wmctrl -lx` or `xprop WM_CLASS` and click the window.", flush=True)
        await asyncio.Event().wait()
        return

    srv = await asyncio.start_server(hub.handle_conn, cfg["server"]["host"], cfg["server"]["port"])
    log.info("tablet UI: http://<this-pc-ip>:%s/%s", cfg["server"]["port"],
             f"?token={cfg['server']['token']}" if cfg["server"]["token"] else "")
    if cfg["fully"]["enabled"]:
        log.info("Fully Kiosk control: %s", cfg["fully"]["url"])
    if not shutil.which("wmctrl"):
        log.warning("wmctrl not found - 'open on PC' will not work until you: sudo apt install wmctrl")

    stop = asyncio.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        hub.loop.add_signal_handler(s, stop.set)
    hb = asyncio.create_task(hub.heartbeat())
    try:
        async with srv:
            await stop.wait()
    finally:
        hb.cancel()
        hub.muter.unmute()
        hub.save_state()
        # end of the day (logout / shutdown / pkill): darken the tablet; nothing would wake it anyway
        try:
            await asyncio.wait_for(hub.fully.sleep(), 10)
        except Exception as e:  # noqa: BLE001 - network may already be down during shutdown
            log.warning("fully sleep on exit failed: %s", e)
        log.info("bye")


def slack_missing(args) -> None:
    cfg, _ = load_config(args.config)
    res = SlackResolver([], cfg["slack"].get("channels"), cfg["slack"].get("users"))
    counts: dict[tuple[str, str], int] = {}
    app = ""
    log_path = Path.home() / ".cache/xfce4/notifyd/log"
    for line in log_path.read_text(errors="replace").splitlines():
        if line.startswith("app_name="):
            app = line[9:].lower()
        elif line.startswith("summary=") and app == "slack":
            m = SlackResolver.SUMMARY_RE.match(line[8:].strip())
            if m:
                key = (m["kind"], m["name"].strip().lstrip("#"))
                counts[key] = counts.get(key, 0) + 1
    print(f"Slack conversations in {log_path} (count, mapped?):")
    for (kind, name), n in sorted(counts.items(), key=lambda kv: -kv[1]):
        mapped = name.lower() in (res.static_channels if kind == "in" else res.static_users)
        section = "channels" if kind == "in" else "users"
        print(f"  {n:4d}  {'ok     ' if mapped else 'MISSING'}  [slack.{section}] \"{name}\"")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", type=Path, help="config.toml (default: ~/.config/desk-notify/config.toml)")
    ap.add_argument("--discover", action="store_true", help="only print incoming notifications (find app names)")
    ap.add_argument("--slack-missing", action="store_true",
                    help="list Slack channels/people from the xfce4-notifyd log that have no mapping yet")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if args.slack_missing:
        slack_missing(args)
        return
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()
