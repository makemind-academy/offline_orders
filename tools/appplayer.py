#!/usr/bin/env python3
"""Drive a running AppPlayer through its debug MCP to verify a sample.

Every sample in this repository is verified the same way: AppPlayer opens the
sample (a bundle folder, or a server that serves its own screen), the driver
reads what is on screen with `ui.text`, taps with `ui.tap`, types with
`ui.type`, and keeps `ui.screenshot` as the capture. Nothing renders outside
the player the reader will use.

Requirements
  * AppPlayer (macOS) with the debug MCP switched on
    (Settings → Developer → Debug MCP, or `defaults write <its bundle id>
    flutter.settings.debug_mcp -bool true` before launch).
  * APPPLAYER_APP   path to AppPlayer.app            (default: /Applications/AppPlayer.app)
  * APPPLAYER_PORT  debug MCP port                   (default: 7931; Pro listens on 7930)
  * APPPLAYER_DOMAIN preferences domain                (default: the app's bundle id)
  * APPPLAYER_LOG_DIR when set: each launch's stdout/stderr goes to player-<time>.log
    there, every open and disconnect is appended to opens.log, and a tile that does
    not open leaves hang-<time>/ (ui.tree, ui.text, screenshot) before the error.

As a library:
    from appplayer import AppPlayer
    ap = AppPlayer()
    ap.register_server("com.example.sample", "Sample", cwd="server")   # stdio: dart run bin/server.dart
    ap.restart()                       # servers are read at launch
    ap.open_server("com.example.sample")
    ap.wait_text("Shelf")
    ap.shot("captures/01_main.png")

As a command:
    python3 tools/appplayer.py register <id> <name> <server-dir>
    python3 tools/appplayer.py install  <bundle-dir>            # copies a .mbd into the player
    python3 tools/appplayer.py restart
    python3 tools/appplayer.py open-server <id> | open-bundle <id>
    python3 tools/appplayer.py text [substring] | tap <text> | tap-id <elementId> | type <text> | shot <file>
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

APP = os.environ.get("APPPLAYER_APP", "/Applications/AppPlayer.app")


def _bundle_id(app: str) -> str | None:
    """The player's own identifier: its preferences and bundle store are named after it."""
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f).get("CFBundleIdentifier")
    except OSError:
        return None


# Which player: the one APPPLAYER_APP points at, whose preferences live under its
# own identifier (`app.appplayer` for Standard, `app.appplayer.pro` for Pro, which
# also takes `APPPLAYER_PORT=7930`). APPPLAYER_DOMAIN overrides it.
DOMAIN = os.environ.get("APPPLAYER_DOMAIN") or _bundle_id(APP) or "app.appplayer"
PORT = int(os.environ.get("APPPLAYER_PORT", "7931"))
BUNDLES = os.path.expanduser(f"~/Library/Application Support/{DOMAIN}/bundles")


# ----------------------------------------------------------------- preferences

# The player is not sandboxed, so its SharedPreferences live in the home
# Preferences folder. `defaults <domain>` would route to a stale sandbox
# container when one exists, so the file is addressed by path.
PLIST = os.path.expanduser(f"~/Library/Preferences/{DOMAIN}.plist")


def _pref_get(key: str, plist: str = PLIST):
    r = subprocess.run(["defaults", "export", plist, "-"], capture_output=True)
    if r.returncode != 0:
        return None
    return plistlib.loads(r.stdout).get(f"flutter.{key}")


def _pref_set(key: str, value: str, plist: str = PLIST) -> None:
    subprocess.run(["defaults", "write", plist, f"flutter.{key}", "-string", value], check=True)


# Fields the player rewrites on its own (connect time, the name a node reports
# about itself). A registration that differs only in these is the same one.
_VOLATILE = {"servers.v1": {"createdAt", "lastConnectedAt", "metadata"},
             "apps.v1": {"name", "metadataJson"}}


def _same(key: str, a: dict, b: dict) -> bool:
    skip = _VOLATILE.get(key, set())
    return {k: v for k, v in a.items() if k not in skip} == {k: v for k, v in b.items() if k not in skip}


def _upsert(key: str, entry: dict, plist: str = PLIST) -> bool:
    """Write [entry] unless an equal one is already there. Returns whether it wrote."""
    raw = _pref_get(key, plist)
    items = json.loads(raw) if raw else []
    current = next((i for i in items if i.get("id") == entry["id"]), None)
    if current is not None and _same(key, current, entry):
        return False
    items = [i for i in items if i.get("id") != entry["id"]]
    items.append(entry)
    _pref_set(key, json.dumps(items), plist)
    return True


def _decode_png(data: bytes):
    """Decode the player's screenshot PNG with the standard library only.

    Handles 8- and 16-bit RGB/RGBA, non-interlaced — what ui.screenshot returns
    (players built with newer Flutter SDKs return 16-bit RGBA).
    Returns (width, height, pixel) where pixel(x, y) gives an (r, g, b) tuple."""
    import struct
    import zlib
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, w = 8, b"", 0
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + length]
        if kind == b"IHDR":
            w, h, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
            if depth not in (8, 16) or color not in (2, 6) or interlace:
                raise ValueError(f"unsupported PNG (depth {depth}, colour {color}, interlace {interlace})")
            # Filters work on bytes per pixel; a 16-bit sample is two bytes.
            sample = depth // 8
            bpp = (4 if color == 6 else 3) * sample
        elif kind == b"IDAT":
            idat += chunk
        pos += 12 + length
    raw, stride = zlib.decompress(idat), w * bpp
    out, prev = bytearray(), bytearray(stride)
    for row in range(h):
        f = raw[row * (stride + 1)]
        line = bytearray(raw[row * (stride + 1) + 1:(row + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if f == 1:
                line[i] = (line[i] + a) & 0xFF
            elif f == 2:
                line[i] = (line[i] + b) & 0xFF
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 0xFF
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
        out += line
        prev = line

    def pixel(x, y):
        # For 16-bit samples the high byte (big-endian, first) is the 8-bit value.
        i = y * stride + x * bpp
        return out[i], out[i + sample], out[i + 2 * sample]

    return w, h, pixel


def _open_file(port: int) -> str:
    """The label of the tile a sample left open — samples run in separate
    processes, so the next one learns it from here."""
    return os.path.join(tempfile.gettempdir(), f"appplayer-driver-{port}.open")


LOG_DIR = os.environ.get("APPPLAYER_LOG_DIR", "")
# The launcher's top bar covers the screen above this line; a tap there does not reach a tile.
TOP_BAR_BOTTOM = 64


def _note(line: str) -> None:
    if LOG_DIR:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "opens.log"), "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {line}\n")


def _remember_open(port: int, label: str) -> None:
    _note(f"open {label}" if label else "closed")
    with open(_open_file(port), "w") as f:
        f.write(label)


def _recall_open(port: int) -> str:
    try:
        return open(_open_file(port)).read().strip()
    except FileNotFoundError:
        return ""


def _descendants(pid: str) -> list[str]:
    """Every process started by [pid], directly or through its children."""
    out = []
    kids = subprocess.run(["pgrep", "-P", pid], capture_output=True, text=True).stdout.split()
    for k in kids:
        out.append(k)
        out.extend(_descendants(k))
    return out


def _tree_digest(root: str) -> str:
    h = hashlib.sha256()
    for d, dirs, files in sorted(os.walk(root)):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(d, f)
            h.update(os.path.relpath(p, root).encode())
            with open(p, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()


class AppPlayer:
    def __init__(self, port: int = PORT, app: str = APP, domain: str = DOMAIN):
        # Two players of different tiers can be driven from one script: each
        # instance addresses its own preferences file.
        self.plist = os.path.expanduser(f"~/Library/Preferences/{domain}.plist")
        self.port, self.app = port, app
        self.sid = None
        self.path = None

    # ------------------------------------------------------------- lifecycle
    def register_server(self, server_id: str, name: str, server_dir: str,
                        command: str = "dart", args: list[str] | None = None,
                        description: str = "") -> None:
        """Register a stdio MCP server as a launcher app, the way a person can on
        the add-app screen: a command and its arguments, no working folder. An
        argument under `bin/` is made absolute against `server_dir`, so the
        server must find its own files from its location, as every MCP client
        requires. Already registered as is: nothing is written and the running
        player is kept."""
        base = os.path.abspath(server_dir)
        arguments = [os.path.join(base, a) if a.startswith("bin/") else a
                     for a in (args or ["run", "bin/server.dart"])]
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        wrote = _upsert("servers.v1", plist=self.plist, entry={
            "id": server_id, "name": name, "description": description,
            "transportType": "stdio",
            "transportConfig": {"command": command, "arguments": arguments},
            "createdAt": now, "lastConnectedAt": None, "isFavorite": False, "metadata": None,
        })
        wrote |= _upsert("apps.v1", plist=self.plist, entry={
            "id": server_id, "name": name, "type": "server", "serverConfigId": server_id,
            "dashboardLayout": "grid", "dashboardSize": "twoByTwo", "trustLevel": "basic",
        })

    def register_http_server(self, server_id: str, name: str, base_url: str, description: str = "") -> None:
        """Register a streamable-HTTP MCP server (one process several clients share)."""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        wrote = _upsert("servers.v1", plist=self.plist, entry={
            "id": server_id, "name": name, "description": description,
            "transportType": "streamableHttp", "transportConfig": {"baseUrl": base_url},
            "createdAt": now, "lastConnectedAt": None, "isFavorite": False, "metadata": None,
        })
        wrote |= _upsert("apps.v1", plist=self.plist, entry={
            "id": server_id, "name": name, "type": "server", "serverConfigId": server_id,
            "dashboardLayout": "grid", "dashboardSize": "twoByTwo", "trustLevel": "basic",
        })

    def remove_server(self, server_id: str) -> None:
        """Forget a server registered by `register_server` / `register_http_server`,
        so a later run's tile lookup by label meets one tile, not two. Read at
        the next launch."""
        for key in ("servers.v1", "apps.v1"):
            raw = _pref_get(key, self.plist)
            entries = json.loads(raw) if raw else []
            kept = [e for e in entries if e.get("id") != server_id and e.get("serverConfigId") != server_id]
            if len(kept) != len(entries):
                _pref_set(key, json.dumps(kept), self.plist)

    def install_bundle(self, bundle_dir: str) -> str:
        """Copy a .mbd folder into the player's bundle store. Returns its id."""
        man = json.load(open(os.path.join(bundle_dir, "manifest.json")))
        bid = man["manifest"]["id"]
        dst = os.path.join(BUNDLES, bid)
        if os.path.exists(dst) and _tree_digest(dst) == _tree_digest(bundle_dir):
            return bid
        if os.path.exists(dst):
            shutil.rmtree(dst)
        shutil.copytree(bundle_dir, dst)
        return bid

    def _listening(self) -> bool:
        r = subprocess.run(["lsof", f"-tiTCP:{self.port}", "-sTCP:LISTEN"], capture_output=True, text=True)
        return bool(r.stdout.strip())

    def restart(self, width: int = 1280, height: int = 900) -> None:
        """Bring the player to its launcher at [width] x [height], every app closed.

        A running player is reused: back to the launcher, then the tile that was
        open is disconnected from its context menu (its stdio server exits, the
        next open starts it fresh). The player is launched only when it is not
        running."""
        self._size = (width, height)
        if self._listening() and self._back_to_launcher():
            self._disconnect_last()
            self._resize(width, height)
            return
        self._relaunch(width, height)

    def _back_to_launcher(self) -> bool:
        self.sid = self.path = None
        for _ in range(6):
            try:
                if self.at_launcher():
                    return True
                self.home()
            except Exception:  # noqa: BLE001 — a player that cannot answer gets relaunched
                return False
            time.sleep(0.8)
        return self.at_launcher()

    def _disconnect_last(self) -> None:
        """Right-click the last opened tile and choose Disconnect."""
        label = _recall_open(self.port)
        if not label:
            return
        hits = [r for t, r in self.texts(label) if t == label]
        if hits:
            r = hits[-1]
            self._text_result("ui.tap", {"x": r[0] + r[2] / 2, "y": r[1] - 20, "button": "secondary"})
            for _ in range(10):
                time.sleep(0.3)
                if self.has_text("Disconnect"):
                    self.tap("Disconnect")
                    break
        _remember_open(self.port, "")

    def _resize(self, width: int, height: int) -> None:
        # Only the size: captures come from the player's own renderer, and the
        # player reopens where it was last left, so its position stays with
        # whoever is using this machine.
        subprocess.run(["osascript", "-e",
                        f'tell application "System Events" to tell process "AppPlayer" '
                        f'to set size of front window to {{{width}, {height}}}'],
                       capture_output=True)
        time.sleep(0.5)

    def _relaunch(self, width: int, height: int) -> None:
        """Quit the player that owns the debug port (only that one), launch, resize."""
        r = subprocess.run(["lsof", f"-tiTCP:{self.port}", "-sTCP:LISTEN"], capture_output=True, text=True)
        # The stdio servers the player started do not end when it does; note
        # them while they are still its children and end them after it.
        started = [c for pid in r.stdout.split() for c in _descendants(pid)]
        for pid in r.stdout.split():
            subprocess.run(["kill", pid])
        for _ in range(40):
            if not self._listening():
                break
            time.sleep(0.5)
        for pid in started:
            subprocess.run(["kill", pid], capture_output=True)
        subprocess.run(["defaults", "write", self.plist, "flutter.settings.debug_mcp", "-bool", "true"], check=True)
        # -g: launch without bringing the player to the front. The gate relaunches it
        # for every sample; activating it each time takes the keyboard and the
        # screen away from whoever is working on this machine.
        out = []
        if LOG_DIR:
            os.makedirs(LOG_DIR, exist_ok=True)
            log = os.path.join(LOG_DIR, f"player-{time.strftime('%H%M%S')}.log")
            out = ["--stdout", log, "--stderr", log]
            _note(f"launch {log}")
        subprocess.run(["open", "-g", "-n", *out, self.app], check=True)
        for _ in range(60):
            if self._listening():
                break
            time.sleep(1)
        else:
            raise SystemExit(f"AppPlayer did not open its debug MCP on {self.port}")
        time.sleep(1.5)
        self._resize(width, height)
        self.sid = self.path = None
        # The port opens before the launcher has built its grid; with a few
        # hundred apps registered, or on a busy machine, the first calls time
        # out. Wait until the launcher answers before anyone drives it.
        for _ in range(8):
            try:
                if self.at_launcher():
                    break
            except (Exception, SystemExit):  # noqa: BLE001 — not answering yet
                self.sid = self.path = None
            time.sleep(2)

    # -------------------------------------------------------------------- mcp
    def _post(self, path, payload):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream",
                     **({"Mcp-Session-Id": self.sid} if self.sid else {})}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.headers.get("Mcp-Session-Id"):
                self.sid = r.headers["Mcp-Session-Id"]
            raw = r.read().decode()
        if raw.startswith("event:") or "\ndata:" in raw or raw.startswith("data:"):
            raw = "\n".join(l[5:].strip() for l in raw.splitlines() if l.startswith("data:"))
        return json.loads(raw) if raw.strip() else None

    def _ensure(self):
        if self.path:
            return
        for p in ("/mcp", "/", "/message"):
            try:
                r = self._post(p, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "sample-verify", "version": "1"}}})
            except Exception:
                continue
            if r and "result" in r:
                self.path = p
                self._post(p, {"jsonrpc": "2.0", "method": "notifications/initialized"})
                return
        raise SystemExit(f"no debug MCP on port {self.port} — is AppPlayer running with Debug MCP on?")

    def call(self, name, args=None):
        self._ensure()
        r = self._post(self.path, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                   "params": {"name": name, "arguments": args or {}}})
        res = r.get("result", r)
        return res

    def _text_result(self, name, args=None):
        res = self.call(name, args)
        out = [c["text"] for c in res.get("content", []) if c.get("type") == "text"]
        return json.loads(out[0]) if out and out[0].lstrip().startswith("{") else out

    # --------------------------------------------------------------- actions
    def open_bundle(self, bundle_id: str):
        return self._text_result("app.open", {"id": bundle_id})

    def at_launcher(self) -> bool:
        """The launcher is the only screen whose bar reads `AppPlayer` at the top-left."""
        return any(t == "AppPlayer" and r[1] < 30 for t, r in self.texts("AppPlayer"))

    def _relaunch_once(self, label: str, open_it):
        """Run [open_it]; when the tile does not open, relaunch the player and try once more.

        A player can reach a state where the launcher answers and taps return ok
        but no tile opens, and a reused player stays in it. Its state is kept
        first, then the player that owns the debug port is launched fresh."""
        try:
            return open_it()
        except AssertionError as e:
            if "did not open" not in str(e):
                raise
            try:
                self._keep_hang(label)
            except Exception:  # noqa: BLE001 — a player that cannot answer is relaunched all the same
                pass
            _note(f"relaunch after '{label}' did not open")
            self._relaunch(*getattr(self, "_size", (1280, 900)))
            return open_it()

    def open_server(self, server_id: str, name: str | None = None):
        """From the launcher: tap the tile registered for this server (by its label)
        and wait until the launcher has gone — a tap that lands while the grid is
        still settling is silently lost, so it is retried. A player that opens no
        tile at all is relaunched once."""
        label = name or self._app_name(server_id)
        return self._relaunch_once(label, lambda: self._open_server(server_id, label))

    def _open_server(self, server_id: str, label: str):
        for attempt in range(6):
            hits = None
            for _ in range(20):
                hits = [r for t, r in self.texts(label) if t == label]
                if hits:
                    break
                time.sleep(0.5)
            if not hits:
                # With many apps registered the tile can sit below the fold.
                return self._open_tile(label)
            r = hits[-1]
            if r[1] - 20 < TOP_BAR_BOTTOM:
                # The icon is under the top bar; _open_tile brings the row down first.
                return self._open_tile(label)
            # The label sits under the icon; the whole tile is the tap target.
            self._text_result("ui.tap", {"x": r[0] + r[2] / 2, "y": r[1] - 20})
            for _ in range(20):
                time.sleep(0.5)
                if not self.at_launcher():
                    _remember_open(self.port, label)
                    return {"ok": True, "opened": server_id}
        raise AssertionError(f"launcher tile '{label}' did not open (label at {r})")

    def _keep_hang(self, label: str) -> None:
        """What a player that stopped opening tiles looks like, kept before anyone restarts it."""
        if not LOG_DIR:
            return
        d = os.path.join(LOG_DIR, f"hang-{time.strftime('%H%M%S')}")
        os.makedirs(d, exist_ok=True)
        _note(f"hang on '{label}' -> {d}")
        for name, tool in (("tree.json", "ui.tree"), ("text.json", "ui.text")):
            with open(os.path.join(d, name), "w") as f:
                json.dump(self.call(tool), f, ensure_ascii=False, indent=1)
        self.shot(os.path.join(d, "screen.png"))

    def scroll(self, dy: float, x: float | None = None, y: float | None = None):
        """Scroll the surface under a point by `dy` logical pixels (positive: down)."""
        args = {"dy": dy}
        if x is not None and y is not None:
            args.update({"x": x, "y": y})
        return self._text_result("ui.scroll", args)

    def open_tile(self, label: str, step: float = 400, drag_x: float | None = None,
                  drag_from_y: float | None = None, drag_to_y: float | None = None):
        """Open a launcher tile by label, scrolling the grid until it is on screen.
        The `drag_*` arguments are accepted for older callers and no longer used.

        The grid builds only the rows near the viewport, and it reopens where it
        was last left. A drag flings: with a few hundred tiles one drag goes from
        the first row to the last and the rows between are never built, so a tile
        there is never seen. `ui.scroll` moves by exactly what it is asked: go to
        the top, then come down less than a screen at a time. A player that
        opens no tile at all is relaunched once."""
        return self._relaunch_once(label, lambda: self._open_tile(label, step))

    def _open_tile(self, label: str, step: float = 400):
        def find():
            return [r for t, r in self.texts(label) if t == label]

        def tap_it(hits):
            # A tap that lands while the grid is still settling from the
            # scroll is lost; look the tile up again and tap again.
            r = hits[-1]
            for _ in range(4):
                hits = find() or hits
                r = hits[-1]
                if r[1] - 20 < TOP_BAR_BOTTOM:
                    # The icon above the label is under the top bar, and a
                    # tap there lands on the bar. Bring the row back down.
                    self.scroll(-160)
                    time.sleep(0.6)
                    continue
                self._text_result("ui.tap", {"x": r[0] + r[2] / 2, "y": r[1] - 20})
                for _ in range(10):
                    time.sleep(0.5)
                    if not self.at_launcher():
                        _remember_open(self.port, label)
                        return {"ok": True, "opened": label}
            raise AssertionError(f"tile '{label}' did not open (label at {r})")

        hits = find()
        if hits:
            return tap_it(hits)
        self.scroll(-100000)                      # to the first row, wherever it was left
        time.sleep(0.6)
        seen = None
        for _ in range(200):
            hits = find()
            if hits:
                return tap_it(hits)
            now = sorted(self.texts(""))
            if now == seen:                       # the last row: nothing moved
                break
            seen = now
            self.scroll(step)
            time.sleep(0.5)
        raise AssertionError(f"tile '{label}' not found after scrolling")

    def _app_name(self, server_id: str) -> str:
        raw = _pref_get("apps.v1", self.plist)
        for a in json.loads(raw) if raw else []:
            if a.get("id") == server_id:
                return a["name"]
        raise KeyError(server_id)

    def texts(self, contains: str = ""):
        r = self._text_result("ui.text", {"contains": contains} if contains else {})
        if not isinstance(r, dict):          # the page is mid-load; nothing is on screen yet
            sys.stderr.write(f"ui.text: {str(r)[:200]}\n")
            return []
        return [(t["text"], [round(x) for x in t["rect"]]) for t in r.get("texts", []) if t["rect"][0] >= 0]

    def has_text(self, contains: str) -> bool:
        return any(contains in t for t, _ in self.texts(contains))

    def _wait(self, test, timeout: float, message: str) -> None:
        """Poll until `test()` holds, with one last look after the time is up.

        A failure says what the screen showed, when, and how long the player took
        to answer, so a screen that never changed and a player that stopped
        answering read differently in the log."""
        end = time.time() + timeout
        slowest = 0.0
        while True:
            began = time.time()
            ok = test()
            last = time.time() - began
            slowest = max(slowest, last)
            if ok:
                return
            if time.time() >= end:
                break
            time.sleep(0.5)
        raise AssertionError(f"{message} after {timeout:g} s\n{self._evidence(last, slowest)}")

    def _evidence(self, last: float, slowest: float) -> str:
        stamp = time.strftime("%H:%M:%S")
        head = f"   at {stamp} · last read took {last:.2f} s · slowest read {slowest:.2f} s"
        try:
            began = time.time()
            shown = [t for t, _ in self.texts("")]
            took = time.time() - began
        except Exception as e:  # the player is not answering at all
            return f"{head}\n   the player did not answer a read of the screen: {e!r}"
        rows = "\n".join(f"   | {t}" for t in shown) or "   | (no text on screen)"
        return f"{head}\n   the player answered in {took:.2f} s; on screen:\n{rows}"

    def wait_text(self, contains: str, timeout: float = 40) -> None:
        self._wait(lambda: self.has_text(contains), timeout, f"'{contains}' never appeared on screen")

    def wait_exact(self, text: str, timeout: float = 40) -> None:
        """Wait for a widget whose whole label is `text`.

        `wait_text` matches a substring, so it also matches the button that was
        just pressed ("Dim 30 %" contains "30 %"). A readout is its own label.
        """
        self._wait(lambda: any(t == text for t, _ in self.texts(text)), timeout, f"no widget reads exactly '{text}'")

    def wait_gone(self, contains: str, timeout: float = 40) -> None:
        """Wait until `contains` is off screen — a page left, a row cleared."""
        self._wait(lambda: not self.has_text(contains), timeout, f"'{contains}' is still on screen")

    def expect_painted(self, text: str, min_pixels: int = 20) -> None:
        """The text is on screen and actually painted where ui.text says it is.

        ui.text also reports a row clipped out of a fixed-height box or scrolled
        out of view, with a rect where nothing of it shows. A painted label
        leaves glyph pixels in its rect; a clipped one leaves the background."""
        rows = [r for t, r in self.texts(text) if t == text] or [r for t, r in self.texts(text) if text in t]
        if not rows:
            raise AssertionError(f"'{text}' is not on screen")
        res = self.call("ui.screenshot", {})
        png = next(base64.b64decode(c["data"]) for c in res.get("content", []) if c.get("type") == "image")
        width, height, px = _decode_png(png)
        x, y, w, h = rows[0]
        if x + w <= 0 or y + h <= 0 or x >= width or y >= height:
            raise AssertionError(f"'{text}' lies outside the window")
        bg = px(min(width - 1, max(0, x - 4)), min(height - 1, max(0, y + h // 2)))
        marks = sum(1 for yy in range(max(0, y), min(height, y + h)) for xx in range(max(0, x), min(width, x + w))
                    if sum(abs(a - b) for a, b in zip(px(xx, yy), bg)) > 60)
        if marks < min_pixels:
            raise AssertionError(f"'{text}' is reported at {rows[0]} but nothing of it is painted there "
                                 f"(clipped or scrolled out of view)")

    def expect_text(self, contains: str) -> None:
        if not self.has_text(contains):
            raise AssertionError(f"'{contains}' is not on screen")

    def expect_no_text(self, contains: str) -> None:
        if self.has_text(contains):
            raise AssertionError(f"'{contains}' is on screen and should not be")

    def expect_aligned(self, contains: str, min_rows: int = 2, edge: str = "right") -> None:
        """Values of one kind sit in one column: every text containing `contains`
        ends at the same x (right-aligned fixed cells; `edge="left"` for a
        left-aligned column). Fails on a drifting column."""
        rows = [r for t, r in self.texts(contains) if contains in t]
        if len(rows) < min_rows:
            raise AssertionError(f"'{contains}': only {len(rows)} row(s) on screen")
        if edge == "left":
            rows = [[r[0], r[1], 0, r[3]] for r in rows]
        # A header or a total may carry the same text once; a *column* is the
        # group that repeats. That group must hold `min_rows` and be the only one.
        # Layout rects are fractional, so two cells that share a column can round
        # a pixel apart. A column is a cluster, not an exact number.
        found = sorted(round(r[0] + r[2]) for r in rows)
        groups, current = [], [found[0]]
        for x in found[1:]:
            if x - current[-1] <= 1:
                current.append(x)
            else:
                groups.append(current); current = [x]
        groups.append(current)
        # Other money on the screen (a total, a tax line) forms its own small
        # group; what must not happen is the list column itself breaking up.
        if max(len(g) for g in groups) < min_rows:
            raise AssertionError(
                f"'{contains}' drifts across columns: {edge} edges {[g for g in groups]}")

    def tap(self, text: str, idx: int = 0):
        """Tap the widget showing `text`. An exact match (a button label) wins
        over a longer text that merely contains it (a row that names the same thing);
        among equals the first on screen (the control row sits above the list)."""
        hits = self.texts(text)
        exact = [r for t, r in hits if t == text]
        rows = sorted(exact or [r for t, r in hits if text in t], key=lambda r: (r[1], r[0]))
        if not rows:
            raise AssertionError(f"'{text}' is not on screen to tap")
        t = rows[idx]
        return self._text_result("ui.tap", {"x": t[0] + t[2] / 2, "y": t[1] + t[3] / 2})

    def drag(self, x: float, y: float, to_x: float, to_y: float, hold_ms: int = 600):
        """Press, hold, and move to another point — a card between columns, a node onto another."""
        return self._text_result("ui.drag", {"x": x, "y": y, "toX": to_x, "toY": to_y, "holdMs": hold_ms})

    def rect(self, text: str, idx: int = 0):
        rows = sorted([r for t, r in self.texts(text) if t == text], key=lambda r: (r[1], r[0]))
        if not rows:
            raise AssertionError(f"'{text}' is not on screen")
        return rows[idx]

    def tap_at(self, x: float, y: float):
        return self._text_result("ui.tap", {"x": x, "y": y})

    def tap_id(self, element_id: str):
        return self._text_result("ui.tap", {"elementId": element_id})

    def type(self, text: str, submit: bool = True, clear: bool = True):
        return self._text_result("ui.type", {"text": text, "clear": clear, "submit": submit})

    def shot(self, path: str, area: dict | None = None) -> None:
        res = self.call("ui.screenshot", {"area": area} if area else {})
        for c in res.get("content", []):
            if c.get("type") == "image":
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                open(path, "wb").write(base64.b64decode(c["data"]))
                return
        raise RuntimeError("no image in ui.screenshot result")

    def home(self):
        """Back to the launcher: the renderer's back control."""
        return self._text_result("ui.tap", {"elementId": "app.back"})


def _main(argv):
    ap = AppPlayer()
    cmd, rest = argv[0], argv[1:]
    if cmd == "register":
        ap.register_server(rest[0], rest[1], rest[2]); print("registered", rest[0])
    elif cmd == "install":
        print(ap.install_bundle(rest[0]))
    elif cmd == "restart":
        ap.restart(); print("restarted on", ap.port)
    elif cmd == "open-server":
        print(ap.open_server(rest[0]))
    elif cmd == "open-bundle":
        print(ap.open_bundle(rest[0]))
    elif cmd == "text":
        for t in ap.texts(rest[0] if rest else ""): print(t)
    elif cmd == "tap":
        print(ap.tap(rest[0]))
    elif cmd == "tap-id":
        print(ap.tap_id(rest[0]))
    elif cmd == "type":
        print(ap.type(rest[0]))
    elif cmd == "shot":
        ap.shot(rest[0]); print("wrote", rest[0])
    else:
        print(__doc__)


if __name__ == "__main__":
    _main(sys.argv[1:])
