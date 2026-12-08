#!/usr/bin/env python3
"""display.py — Local tally display for HIDProxBox.

Two rendering backends:
  pygame  — full-screen (or windowed) HDMI/touchscreen output.  Used when
             DISPLAY is available and pygame is installed.
  curses  — terminal fallback for SSH monitoring sessions.

Usage:
  python display.py [--host HOST] [--port PORT] [--curses]
                    [--fullscreen | --windowed] [--read-only]

Polls GET /api/status at DISPLAY_POLL_MS intervals (default 100 ms, 10 Hz).
Tapping a computer tile (or pressing 1–4) POSTs /api/computer/<n>; pass
--read-only, or set DISPLAY_TOUCH_ENABLED = False, for a look-but-don't-touch
tally.  Everything goes over the web UI HTTP API — no daemon code is imported.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# Optional imports — resolved at runtime
# ---------------------------------------------------------------------------
try:
    import pygame
    _PYGAME_OK = True
except ImportError:
    _PYGAME_OK = False

try:
    import curses as _curses
    _CURSES_OK = True
except ImportError:
    _CURSES_OK = False

# ---------------------------------------------------------------------------
# Config defaults (overridable via config.py)
# ---------------------------------------------------------------------------
try:
    import config as _cfg
    _WIDTH       = getattr(_cfg, "DISPLAY_WIDTH",       480)
    _HEIGHT      = getattr(_cfg, "DISPLAY_HEIGHT",      320)
    _FULLSCREEN  = getattr(_cfg, "DISPLAY_FULLSCREEN",  False)
    _TOUCH       = getattr(_cfg, "DISPLAY_TOUCH_ENABLED", True)
    _POLL_MS     = getattr(_cfg, "DISPLAY_POLL_MS",     100)
    _WEB_HOST    = getattr(_cfg, "WEB_UI_HOST",         "127.0.0.1")
    _WEB_PORT    = getattr(_cfg, "WEB_UI_PORT",         8080)
    _WEB_TOKEN   = str(getattr(_cfg, "WEB_UI_AUTH_TOKEN", "") or "").strip()
    _NAMES       = getattr(_cfg, "COMPUTER_NAMES",      {1:"PC 1",2:"PC 2",3:"PC 3",4:"PC 4"})
    _NUM_SLOTS   = len(getattr(_cfg, "COMPUTERS",       {1:None,2:None,3:None,4:None}))
except ImportError:
    _WIDTH, _HEIGHT, _FULLSCREEN, _POLL_MS = 480, 320, False, 100
    _TOUCH = True
    _WEB_HOST, _WEB_PORT, _WEB_TOKEN = "127.0.0.1", 8080, ""
    _NAMES = {1: "PC 1", 2: "PC 2", 3: "PC 3", 4: "PC 4"}
    _NUM_SLOTS = 4

# Colour palette.  Red belongs to the offline banner alone: if the active tile
# were also red, the two states this display exists to separate — "PC 3 is live"
# and "I have no idea what is live" — would look the same across a room.
_C_BG        = (20,  20,  20)
_C_ACTIVE    = (0,   200, 80)
_C_INACTIVE  = (60,  60,  60)
_C_TEXT_ON   = (0,   0,   0)
_C_TEXT_OFF  = (180, 180, 180)
_C_LABEL     = (200, 200, 200)
_C_MODE_BG   = (40,  40,  40)
_C_MODE_ACT  = (0,   140, 200)
_C_OFFLINE   = (170, 40,  30)    # daemon was up and went away — alarm
_C_CONNECT   = (70,  70,  90)    # never reached the daemon yet — neutral
_C_BANNER_FG = (255, 255, 255)
_C_PENDING   = (235, 235, 235)   # tap accepted, waiting for the daemon

# Link states.  A tally light that lies is worse than one that is dark, so the
# renderers only assert an active computer while the link is ONLINE.
LINK_CONNECTING = "connecting"
LINK_ONLINE     = "online"
LINK_OFFLINE    = "offline"

_BANNER = {
    LINK_CONNECTING: "Connecting to HIDProxBox…",
    LINK_OFFLINE:    "DAEMON OFFLINE",
}

# HTTP read timeout for one status poll.  tools/hw_qa.py asserts the daemon
# answers /api/status well inside this budget during a paste.
_FETCH_TIMEOUT_S = 0.5

# ---------------------------------------------------------------------------
# State fetch
# ---------------------------------------------------------------------------

def _poll_interval_s() -> float:
    """DISPLAY_POLL_MS as seconds, sanitised.

    A config of 0 (or a negative/garbage value) used to reach
    ``clock.tick(1000 / _POLL_MS)`` and raise ZeroDivisionError on startup.
    """
    try:
        ms = float(_POLL_MS)
    except (TypeError, ValueError):
        ms = 100.0
    if not ms > 0:                      # also catches NaN
        ms = 100.0
    return min(max(ms, 10.0), 5000.0) / 1000.0


def _auth_headers(token: str | None) -> dict[str, str]:
    """Header carrying the web UI's shared secret, or {} when there is none.

    The daemon requires this on every endpoint once config.WEB_UI_AUTH_TOKEN
    is set. display.py reads the same config.py, so a local tally keeps working
    without any extra setup; ``token`` only has to be passed explicitly when
    pointing --host at a different box.
    """
    token = _WEB_TOKEN if token is None else token
    return {"X-Auth-Token": token} if token else {}


def _fetch_status(host: str, port: int,
                  timeout: float = _FETCH_TIMEOUT_S,
                  token: str | None = None) -> dict | None:
    url = f"http://{host}:{port}/api/status"
    try:
        req = urllib.request.Request(url, headers=_auth_headers(token))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read())
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


class StatusPoller:
    """Polls /api/status on a worker thread and tracks link liveness.

    The renderers used to call _fetch_status() inline, so a hung daemon stalled
    the UI for up to one HTTP timeout per frame and stopped answering QUIT / q.
    Here the render loop only ever reads a snapshot, which never blocks.
    """

    def __init__(self, host: str, port: int,
                 interval: float | None = None,
                 timeout: float = _FETCH_TIMEOUT_S,
                 grace: float | None = None,
                 token: str | None = None) -> None:
        self._host = host
        self._port = port
        self._token = token
        self._interval = _poll_interval_s() if interval is None else interval
        self._timeout = timeout
        # How long a successful poll stays trustworthy.  One in-flight timeout
        # plus a couple of poll periods, floored so a fast poll rate does not
        # flap the banner on a single dropped request.
        self._grace = grace if grace is not None else max(
            1.0, timeout + 2 * self._interval)

        self._lock = threading.Lock()
        self._state: dict | None = None
        self._last_ok: float | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="display-poll", daemon=True)

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> "StatusPoller":
        self._thread.start()
        return self

    def stop(self, join: float = 0.0) -> None:
        """Signal the poller to exit.  Does not wait by default.

        Joining would reintroduce the stall this class exists to remove: a hung
        daemon keeps the worker inside urlopen() for a full timeout, so a
        blocking stop() makes quitting take that long. The thread is a daemon
        and the stop flag is already set, so it winds itself up.
        """
        self._stop.set()
        if join > 0 and self._thread.is_alive():
            self._thread.join(timeout=join)

    def __enter__(self) -> "StatusPoller":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()

    # -- polling ------------------------------------------------------------
    def _poll_once(self) -> None:
        state = _fetch_status(self._host, self._port, self._timeout, self._token)
        with self._lock:
            if state is not None:
                self._state = state
                self._last_ok = time.monotonic()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._poll_once()
            self._stop.wait(self._interval)

    # -- readout ------------------------------------------------------------
    def snapshot(self) -> tuple[dict | None, str]:
        """Return (last good state, link state).  Never blocks on the network."""
        with self._lock:
            state, last_ok = self._state, self._last_ok
        if last_ok is None:
            return None, LINK_CONNECTING
        if time.monotonic() - last_ok > self._grace:
            return state, LINK_OFFLINE
        return state, LINK_ONLINE


def _view(state: dict | None, link: str) -> dict:
    """Collapse (state, link) into exactly what gets painted.

    Off ONLINE the view carries no active computer and no modes: a stale frame
    confidently showing "PC 2 active" in green on a dead box is this device's
    worst failure mode.
    """
    if link != LINK_ONLINE or not state:
        return {"link": link, "active": 0, "in": None, "out": None}
    active = state.get("active_computer", 0)
    return {
        "link":   LINK_ONLINE,
        "active": active if isinstance(active, int) else 0,
        "in":     str(state.get("input_mode",  "?")),
        "out":    str(state.get("output_mode", "?")),
    }


# ---------------------------------------------------------------------------
# Switching
# ---------------------------------------------------------------------------

class Switcher:
    """POST /api/computer/<n> off the render thread.

    A tap must never block the frame loop. The daemon can be slow or wedged,
    and a touchscreen that freezes for a timeout on every press reads as a dead
    box — so the request goes to a worker and the UI keeps painting.

    The reply is deliberately ignored: StatusPoller is the single source of
    truth for what is live. The tap only nudges the daemon, and the next poll
    says whether the nudge took. Until then the tapped tile is outlined, so a
    press is visibly acknowledged even if the switch itself is slow.
    """

    def __init__(self, host: str, port: int,
                 timeout: float = 2.0, confirm_s: float = 1.5,
                 token: str | None = None) -> None:
        self._host = host
        self._port = port
        self._token = token
        self._timeout = timeout
        self._confirm_s = confirm_s
        self._lock = threading.Lock()
        self._inflight = False
        self._pending = 0
        self._pending_at = 0.0

    def request(self, slot: int) -> bool:
        """Ask the daemon to select ``slot``.  Returns False if ignored.

        One request at a time: a row of impatient taps on a touchscreen must
        not pile up a queue of switches the operator then watches play out.
        """
        if not 1 <= slot <= _NUM_SLOTS:
            return False
        with self._lock:
            if self._inflight:
                return False
            self._inflight = True
            self._pending = slot
            self._pending_at = time.monotonic()
        threading.Thread(target=self._send, args=(slot,),
                         name="display-switch", daemon=True).start()
        return True

    def _send(self, slot: int) -> None:
        url = f"http://{self._host}:{self._port}/api/computer/{slot}"
        try:
            req = urllib.request.Request(url, method="POST",
                                         headers=_auth_headers(self._token))
            with urllib.request.urlopen(req, timeout=self._timeout):
                pass
        except Exception:
            pass        # the poller reports the truth; a failed tap just expires
        finally:
            with self._lock:
                self._inflight = False

    def pending(self, active: int) -> int:
        """Slot awaiting confirmation, or 0.

        Clears as soon as the poller agrees, and expires on its own if the
        daemon never obeys — a tap marker that outlives the request would be
        the same lie as a stale tally.
        """
        with self._lock:
            slot, at = self._pending, self._pending_at
            if not slot:
                return 0
            if slot == active or time.monotonic() - at > self._confirm_s:
                self._pending = 0
                return 0
        return slot


# ---------------------------------------------------------------------------
# Geometry — shared by the renderer and the hit test
# ---------------------------------------------------------------------------

def _layout(width: int, height: int, slots: int) -> tuple[list, tuple]:
    """Return ([(slot, (x, y, w, h)), …], status-strip rect).

    Drawing and touch hit-testing read the same geometry from here. Computing
    it twice is how a tile ends up switching the computer next to the one the
    operator pressed.
    """
    pad    = max(4, int(min(width, height) * 0.0375))
    cols   = max(1, min(slots, 4))
    tile_w = max(1, (width - pad * (cols + 1)) // cols)
    tile_h = max(1, int(height * 0.62))
    tiles  = [(i + 1, (pad + i * (tile_w + pad), pad, tile_w, tile_h))
              for i in range(cols)]
    strip_y = pad + tile_h + pad
    strip   = (pad, strip_y, max(1, width - 2 * pad),
               max(1, height - strip_y - pad))
    return tiles, strip


def _fit_font(names, box_w: int, box_h: int, ceiling: int):
    """Largest SysFont at which every name fits inside a tile.

    COMPUTER_NAMES is operator-configurable, and a fixed point size sized off
    the screen height overflowed the tile for anything longer than "PC 1" —
    the labels ran into the neighbouring tiles, so the one thing this display
    has to say unambiguously, which computer is live, became a guess.
    """
    limit_w, limit_h = int(box_w * 0.88), int(box_h * 0.8)
    size = max(8, ceiling)
    while size > 8:
        font = pygame.font.SysFont(None, size)
        if all(font.size(str(n))[0] <= limit_w and font.size(str(n))[1] <= limit_h
               for n in names):
            return font
        size -= 2
    return pygame.font.SysFont(None, 8)


def _hit_slot(pos: tuple[float, float], tiles: list) -> int:
    """Computer slot under ``pos``, or 0 for a tap that hit no tile."""
    x, y = pos
    for slot, (tx, ty, tw, th) in tiles:
        if tx <= x < tx + tw and ty <= y < ty + th:
            return slot
    return 0


# ---------------------------------------------------------------------------
# Pygame renderer
# ---------------------------------------------------------------------------

def _run_pygame(host: str, port: int, fullscreen: bool | None = None,
                touch: bool | None = None, token: str | None = None) -> None:
    pygame.init()
    if fullscreen is None:
        fullscreen = _FULLSCREEN
    if touch is None:
        touch = _TOUCH

    if fullscreen:
        # (0, 0) asks SDL for the panel's native resolution. Passing the
        # windowed 480×320 with the FULLSCREEN flag drove an HDMI kiosk at a
        # scaled 480×320, which put postage-stamp text on a 1080p screen and
        # left touch coordinates disagreeing with the tiles.
        screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
        pygame.mouse.set_visible(False)
    else:
        screen = pygame.display.set_mode((_WIDTH, _HEIGHT))
    pygame.display.set_caption("HIDProxBox")
    clock = pygame.time.Clock()

    width, height = screen.get_size()
    tiles, strip = _layout(width, height, _NUM_SLOTS)
    labels = [_NAMES.get(slot, f"PC {slot}") for slot, _ in tiles]
    _, _, tile_w, tile_h = tiles[0][1]
    font_big   = _fit_font(labels, tile_w, tile_h, max(12, int(height * 0.22)))
    font_small = _fit_font(list(_BANNER.values()) + ["IN: USB   OUT: USB"],
                           strip[2], strip[3], max(8, int(height * 0.10)))

    def draw(v: dict, pending: int = 0) -> None:
        screen.fill(_C_BG)
        active = v["active"]

        # ── Computer tiles ──────────────────────────────────────────────────
        for slot, (x, y, tile_w, tile_h) in tiles:
            is_active = (slot == active)
            bg  = _C_ACTIVE   if is_active else _C_INACTIVE
            fg  = _C_TEXT_ON  if is_active else _C_TEXT_OFF
            pygame.draw.rect(screen, bg, (x, y, tile_w, tile_h), border_radius=10)
            if slot == pending:
                # Acknowledge the press now; the daemon confirms a poll later.
                pygame.draw.rect(screen, _C_PENDING, (x, y, tile_w, tile_h),
                                 width=max(2, tile_h // 40), border_radius=10)
            name = _NAMES.get(slot, f"PC {slot}")
            surf = font_big.render(name, True, fg)
            screen.blit(surf, surf.get_rect(center=(x + tile_w // 2, y + tile_h // 2)))

        # ── Status strip ────────────────────────────────────────────────────
        # Off ONLINE this is the only thing on screen that moves, so it has to
        # carry the reason — a black screen reads as a dead Pi or dead HDMI.
        sx, sy, sw, sh = strip
        strip_bg = {LINK_OFFLINE: _C_OFFLINE,
                    LINK_CONNECTING: _C_CONNECT}.get(v["link"], _C_MODE_BG)
        pygame.draw.rect(screen, strip_bg, strip, border_radius=8)

        if v["link"] == LINK_ONLINE:
            label = f"IN: {v['in'].upper()}   OUT: {v['out'].upper()}"
            fg = _C_LABEL
        else:
            label = _BANNER[v["link"]]
            fg = _C_BANNER_FG
        surf = font_small.render(label, True, fg)
        screen.blit(surf, surf.get_rect(center=(sx + sw // 2, sy + sh // 2)))

        pygame.display.flip()

    poller = StatusPoller(host, port, token=token).start()
    switcher = Switcher(host, port, token=token) if touch else None
    view = _view(*poller.snapshot())
    pending = 0
    draw(view)  # "Connecting…", never a blank frame

    def tap(slot: int) -> None:
        """Act on a tile press.  Ignored unless the link is up.

        Posting a switch to a daemon we cannot reach would light a tile the
        box never selected — the stale-tally failure wearing a different hat.
        """
        if switcher and slot and view["link"] == LINK_ONLINE:
            switcher.request(slot)

    # The poll runs on its own thread now, so the UI tick only governs input
    # latency.  Clamped so DISPLAY_POLL_MS = 0 cannot divide by zero.
    fps = max(5.0, min(60.0, 1.0 / _poll_interval_s()))

    try:
        while True:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    pygame.quit()
                    return
                if event.type == pygame.KEYDOWN:
                    if event.key in (pygame.K_q, pygame.K_ESCAPE):
                        pygame.quit()
                        return
                    # Keyboard parallel to a tap, for a kiosk being set up
                    # over a keyboard before the touch panel is calibrated.
                    if pygame.K_1 <= event.key <= pygame.K_4:
                        tap(event.key - pygame.K_1 + 1)
                elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                    # SDL re-sends each touch as a synthetic click; FINGERDOWN
                    # already covers those, so taking both double-fires.
                    if not getattr(event, "touch", False):
                        tap(_hit_slot(event.pos, tiles))
                elif event.type == getattr(pygame, "FINGERDOWN", -1):
                    # Finger coordinates are normalised 0..1 over the window.
                    tap(_hit_slot((event.x * width, event.y * height), tiles))

            new_view = _view(*poller.snapshot())
            new_pending = switcher.pending(new_view["active"]) if switcher else 0
            if (new_view, new_pending) != (view, pending):
                view, pending = new_view, new_pending
                draw(view, pending)

            clock.tick(fps)
    finally:
        poller.stop()


# ---------------------------------------------------------------------------
# Curses renderer
# ---------------------------------------------------------------------------

def _run_curses(host: str, port: int,
                touch: bool | None = None,
                token: str | None = None) -> None:  # pragma: no cover
    if touch is None:
        touch = _TOUCH

    def _inner(stdscr) -> None:
        interval = _poll_interval_s()
        _curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(max(10, int(interval * 1000)))

        _curses.start_color()
        _curses.init_pair(1, _curses.COLOR_GREEN,  _curses.COLOR_BLACK)
        _curses.init_pair(2, _curses.COLOR_WHITE,  _curses.COLOR_BLACK)
        _curses.init_pair(3, _curses.COLOR_CYAN,   _curses.COLOR_BLACK)
        _curses.init_pair(4, _curses.COLOR_BLACK,  _curses.COLOR_GREEN)
        _curses.init_pair(5, _curses.COLOR_WHITE,  _curses.COLOR_RED)

        poller = StatusPoller(host, port, interval=interval, token=token).start()
        switcher = Switcher(host, port, token=token) if touch else None
        view: dict | None = None
        pending = 0

        try:
            while True:
                ch = stdscr.getch()
                if ch in (ord('q'), ord('Q'), 27):
                    break
                # 1–4 are the terminal's version of a tile tap. Same rule as
                # the touchscreen: no switching a daemon we cannot reach.
                if (switcher and ord('1') <= (ch or 0) <= ord('4')
                        and view and view["link"] == LINK_ONLINE):
                    switcher.request(ch - ord('0'))

                # Redraw on every transition, including offline -> online: the
                # old code `continue`d when the payload was unchanged, so a
                # reconnect left "Connecting…" on screen forever.
                new_view = _view(*poller.snapshot())
                new_pending = switcher.pending(new_view["active"]) if switcher else 0
                if (new_view, new_pending) == (view, pending):
                    continue
                view, pending = new_view, new_pending

                stdscr.clear()
                h, w = stdscr.getmaxyx()
                active = view["active"]

                # Title
                title = "HIDProxBox Tally"
                stdscr.addstr(0, max(0, (w - len(title)) // 2), title,
                              _curses.color_pair(3) | _curses.A_BOLD)

                # Computer slots — nothing is marked active off ONLINE.
                for i in range(_NUM_SLOTS):
                    slot = i + 1
                    name = _NAMES.get(slot, f"PC {slot}")
                    is_active = (slot == active)
                    row = 2 + i
                    if row >= h - 2:
                        break
                    pair = _curses.color_pair(4) if is_active else _curses.color_pair(2)
                    attr = _curses.A_BOLD if is_active else _curses.A_NORMAL
                    if is_active:
                        marker = "▶ "
                    elif slot == pending:
                        marker = "· "       # tap accepted, not yet confirmed
                    else:
                        marker = "  "
                    stdscr.addstr(row, 2, f"{marker}{slot}: {name}", pair | attr)

                # Mode line / link banner
                if view["link"] == LINK_ONLINE:
                    line = f"IN: {view['in'].upper()}  OUT: {view['out'].upper()}"
                    pair = _curses.color_pair(3)
                else:
                    line = _BANNER[view["link"]]
                    pair = (_curses.color_pair(5) | _curses.A_BOLD
                            if view["link"] == LINK_OFFLINE
                            else _curses.color_pair(2))
                stdscr.addstr(min(_NUM_SLOTS + 3, h - 1), 2, line, pair)

                stdscr.refresh()
        finally:
            poller.stop()

    _curses.wrapper(_inner)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="HIDProxBox tally display")
    parser.add_argument("--host",   default=None,
                        help="Web UI host (default: config.WEB_UI_HOST)")
    parser.add_argument("--port",   type=int, default=None,
                        help="Web UI port (default: config.WEB_UI_PORT)")
    parser.add_argument("--curses", action="store_true",
                        help="Force curses terminal renderer")
    # Only needed when --host points at a different box: on the Pi itself
    # display.py reads the same config.py as the daemon, so the token is
    # already there. Pass --token '' to send no token at all.
    parser.add_argument("--token", default=None,
                        help="Web UI shared secret "
                             "(default: config.WEB_UI_AUTH_TOKEN)")
    # README's install section — and the systemd unit it tells operators to
    # paste — start display.py with --fullscreen. argparse rejected it, so that
    # unit exited 2 on every start and Restart=on-failure crash-looped.
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fullscreen", dest="fullscreen", action="store_true",
                      default=None, help="Kiosk mode (default: config.DISPLAY_FULLSCREEN)")
    mode.add_argument("--windowed", dest="fullscreen", action="store_false",
                      help="Force windowed mode")
    parser.add_argument("--read-only", dest="touch", action="store_false",
                        default=None,
                        help="Ignore taps and 1–4; show state only "
                             "(default: config.DISPLAY_TOUCH_ENABLED)")
    args = parser.parse_args()

    host = args.host or _WEB_HOST
    # resolve "0.0.0.0" → localhost for client connections
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    port = args.port or _WEB_PORT

    use_curses = args.curses or not _PYGAME_OK

    if use_curses:
        if not _CURSES_OK:
            sys.exit("Neither pygame nor curses is available — cannot display.")
        # Falling back to curses under systemd (no controlling terminal) dies
        # inside initscr() with a bare "setupterm: could not find terminal"
        # traceback, which reads as a broken display rather than a missing
        # package. hidproxbox-display.service then crash-loops on RestartSec.
        if not sys.stdout.isatty():
            why = ("--curses was requested" if args.curses
                   else "pygame is not installed")
            sys.exit(
                f"display.py: {why}, and the curses renderer needs a terminal "
                f"(stdout is not a TTY).\n"
                f"  On a kiosk/touchscreen Pi install the pygame renderer:\n"
                f"      sudo apt install -y python3-pygame\n"
                f"  To monitor over SSH instead, run display.py in a terminal."
            )
        _run_curses(host, port, args.touch, args.token)
    else:
        _run_pygame(host, port, args.fullscreen, args.touch, args.token)


if __name__ == "__main__":
    main()
