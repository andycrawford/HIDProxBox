#!/usr/bin/env python3
"""display.py — Local tally-light display for HIDProxBox.

Two rendering backends:
  pygame  — full-screen (or windowed) HDMI/touchscreen output.  Used when
             DISPLAY is available and pygame is installed.
  curses  — terminal fallback for SSH monitoring sessions.

Usage:
  python display.py [--host HOST] [--port PORT] [--curses]

Polls GET /api/status at DISPLAY_POLL_MS intervals (default 100 ms, 10 Hz).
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
    _POLL_MS     = getattr(_cfg, "DISPLAY_POLL_MS",     100)
    _WEB_HOST    = getattr(_cfg, "WEB_UI_HOST",         "127.0.0.1")
    _WEB_PORT    = getattr(_cfg, "WEB_UI_PORT",         8080)
    _NAMES       = getattr(_cfg, "COMPUTER_NAMES",      {1:"PC 1",2:"PC 2",3:"PC 3",4:"PC 4"})
    _NUM_SLOTS   = len(getattr(_cfg, "COMPUTERS",       {1:None,2:None,3:None,4:None}))
except ImportError:
    _WIDTH, _HEIGHT, _FULLSCREEN, _POLL_MS = 480, 320, False, 100
    _WEB_HOST, _WEB_PORT = "127.0.0.1", 8080
    _NAMES = {1: "PC 1", 2: "PC 2", 3: "PC 3", 4: "PC 4"}
    _NUM_SLOTS = 4

# Colour palette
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


def _fetch_status(host: str, port: int,
                  timeout: float = _FETCH_TIMEOUT_S) -> dict | None:
    url = f"http://{host}:{port}/api/status"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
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
                 grace: float | None = None) -> None:
        self._host = host
        self._port = port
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
        state = _fetch_status(self._host, self._port, self._timeout)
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
# Pygame renderer
# ---------------------------------------------------------------------------

def _run_pygame(host: str, port: int, fullscreen: bool | None = None) -> None:
    pygame.init()
    if fullscreen is None:
        fullscreen = _FULLSCREEN
    flags = pygame.FULLSCREEN if fullscreen else 0
    screen = pygame.display.set_mode((_WIDTH, _HEIGHT), flags)
    pygame.display.set_caption("HIDProxBox")
    clock = pygame.time.Clock()

    font_big   = pygame.font.SysFont(None, int(_HEIGHT * 0.22))
    font_small = pygame.font.SysFont(None, int(_HEIGHT * 0.10))

    def draw(v: dict) -> None:
        screen.fill(_C_BG)
        active = v["active"]

        # ── Computer tiles ──────────────────────────────────────────────────
        pad   = 12
        cols  = min(_NUM_SLOTS, 4)
        tile_w = (_WIDTH - pad * (cols + 1)) // cols
        tile_h = int(_HEIGHT * 0.62)
        y_tile = pad

        for i in range(cols):
            slot = i + 1
            x = pad + i * (tile_w + pad)
            is_active = (slot == active)
            bg  = _C_ACTIVE   if is_active else _C_INACTIVE
            fg  = _C_TEXT_ON  if is_active else _C_TEXT_OFF
            pygame.draw.rect(screen, bg, (x, y_tile, tile_w, tile_h), border_radius=10)
            name = _NAMES.get(slot, f"PC {slot}")
            surf = font_big.render(name, True, fg)
            screen.blit(surf, surf.get_rect(center=(x + tile_w // 2, y_tile + tile_h // 2)))

        # ── Status strip ────────────────────────────────────────────────────
        # Off ONLINE this is the only thing on screen that moves, so it has to
        # carry the reason — a black screen reads as a dead Pi or dead HDMI.
        strip_y = y_tile + tile_h + pad
        strip_h = _HEIGHT - strip_y - pad
        strip_bg = {LINK_OFFLINE: _C_OFFLINE,
                    LINK_CONNECTING: _C_CONNECT}.get(v["link"], _C_MODE_BG)
        pygame.draw.rect(screen, strip_bg,
                         (pad, strip_y, _WIDTH - 2 * pad, strip_h), border_radius=8)

        if v["link"] == LINK_ONLINE:
            label = f"IN: {v['in'].upper()}   OUT: {v['out'].upper()}"
            fg = _C_LABEL
        else:
            label = _BANNER[v["link"]]
            fg = _C_BANNER_FG
        surf = font_small.render(label, True, fg)
        screen.blit(surf, surf.get_rect(
            center=(pad + (_WIDTH - 2 * pad) // 2, strip_y + strip_h // 2)))

        pygame.display.flip()

    poller = StatusPoller(host, port).start()
    view = _view(*poller.snapshot())
    draw(view)  # "Connecting…", never a blank frame

    # The poll runs on its own thread now, so the UI tick only governs input
    # latency.  Clamped so DISPLAY_POLL_MS = 0 cannot divide by zero.
    fps = max(5.0, min(60.0, 1.0 / _poll_interval_s()))

    try:
        while True:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    pygame.quit()
                    return
                if event.type == pygame.KEYDOWN and event.key == pygame.K_q:
                    pygame.quit()
                    return

            new_view = _view(*poller.snapshot())
            if new_view != view:
                view = new_view
                draw(view)

            clock.tick(fps)
    finally:
        poller.stop()


# ---------------------------------------------------------------------------
# Curses renderer
# ---------------------------------------------------------------------------

def _run_curses(host: str, port: int) -> None:  # pragma: no cover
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

        poller = StatusPoller(host, port, interval=interval).start()
        view: dict | None = None

        try:
            while True:
                ch = stdscr.getch()
                if ch in (ord('q'), ord('Q'), 27):
                    break

                # Redraw on every transition, including offline -> online: the
                # old code `continue`d when the payload was unchanged, so a
                # reconnect left "Connecting…" on screen forever.
                new_view = _view(*poller.snapshot())
                if new_view == view:
                    continue
                view = new_view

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
                    marker = "▶ " if is_active else "  "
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
    # README's install section — and the systemd unit it tells operators to
    # paste — start display.py with --fullscreen. argparse rejected it, so that
    # unit exited 2 on every start and Restart=on-failure crash-looped.
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fullscreen", dest="fullscreen", action="store_true",
                      default=None, help="Kiosk mode (default: config.DISPLAY_FULLSCREEN)")
    mode.add_argument("--windowed", dest="fullscreen", action="store_false",
                      help="Force windowed mode")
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
        _run_curses(host, port)
    else:
        _run_pygame(host, port, args.fullscreen)


if __name__ == "__main__":
    main()
