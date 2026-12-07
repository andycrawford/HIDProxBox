#!/usr/bin/env python3
"""display_ui_test.py — drive display.py's real pygame loop, headless.

smoke_test.py covers the parts of display.py that are pure HTTP and geometry,
because it must run on any host with no display libraries. That leaves the
event wiring — which tap lands on which tile, what a touchscreen's duplicate
events do, whether a tap on a dead daemon is swallowed — untested, and those
are exactly the places this file has gone wrong before.

So this one runs _run_pygame() for real under SDL's dummy video driver against
a stub /api/status + /api/computer, posts synthetic input, and checks both what
the daemon was asked to do and what is actually on screen.

Needs pygame. Not part of the boot smoke test; run it when display.py changes.

  python3 tools/display_ui_test.py          # exits 0 pass / 1 fail
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

W, H = 480, 320
SETTLE = 0.6            # one poll + a frame or two

STATE = {"active_computer": 1, "input_mode": "usb", "output_mode": "usb"}
POSTS: list[str] = []
ALIVE = {"ok": True}
SLOW_POST_S = {"s": 0.0}

_FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  \033[32mPASS\033[0m  " if ok else "\033[31m  FAIL\033[0m  ")
          + name + ("" if ok else f" — {detail}"))
    if not ok:
        _FAILED.append(name)


class _Stub(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not ALIVE["ok"]:
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json(STATE)

    def do_POST(self):
        if SLOW_POST_S["s"]:
            time.sleep(SLOW_POST_S["s"])
        POSTS.append(self.path)
        STATE["active_computer"] = int(self.path.rsplit("/", 1)[1])
        self._json(STATE)

    def log_message(self, *a):
        pass


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # This test drives the real pygame renderer, so it cannot run without it.
    # Say so the way display.py does instead of dumping a ModuleNotFoundError:
    # the README points operators here, and a dev box often has no pygame.
    try:
        import pygame
    except ImportError:
        print("display_ui_test.py: pygame is not installed — nothing to test.\n"
              "  Install the renderer this test exercises:\n"
              "      sudo apt install -y python3-pygame",
              file=sys.stderr)
        return 2

    import display

    display._WIDTH, display._HEIGHT = W, H
    tiles = dict(display._layout(W, H, 4)[0])

    def centre(slot: int) -> tuple[int, int]:
        x, y, w, h = tiles[slot]
        return x + w // 2, y + h // 2

    def pixels(colour) -> int:
        """Count pixels of a colour on a 4-px grid (keeps numpy out of this)."""
        surf = pygame.display.get_surface()
        return sum(1
                   for x in range(0, surf.get_width(), 4)
                   for y in range(0, surf.get_height(), 4)
                   if surf.get_at((x, y))[:3] == colour)

    def lit_slot() -> int:
        """Which tile is painted active, read back off the screen."""
        surf = pygame.display.get_surface()
        for slot, (x, y, w, h) in tiles.items():
            if surf.get_at((x + w // 2, y + h // 2))[:3] == display._C_ACTIVE:
                return slot
        return 0

    def start(**kw):
        t = threading.Thread(target=display._run_pygame,
                             args=("127.0.0.1", port), kwargs=kw, daemon=True)
        t.start()
        time.sleep(1.0)
        return t

    def send(event_type, **kw):
        pygame.event.post(pygame.event.Event(event_type, **kw))
        time.sleep(SETTLE)

    print("\n[1] a tap switches the computer")
    ui = start()
    send(pygame.MOUSEBUTTONDOWN, button=1, pos=centre(3), touch=False)
    check("tap on tile 3 posts /api/computer/3", POSTS == ["/api/computer/3"], f"{POSTS}")
    check("the tile that lights is the one that was tapped", lit_slot() == 3,
          f"tile {lit_slot()} is green, tapped 3")

    print("\n[2] a touchscreen's duplicate events count once")
    POSTS.clear()
    x, y = centre(2)
    send(pygame.FINGERDOWN, x=x / W, y=y / H, touch_id=1, finger_id=1,
         dx=0, dy=0, pressure=1.0)
    # SDL replays every touch as a synthetic click; taking both would switch twice.
    send(pygame.MOUSEBUTTONDOWN, button=1, pos=(x, y), touch=True)
    check("one finger tap -> exactly one switch", POSTS == ["/api/computer/2"], f"{POSTS}")

    print("\n[3] presses that are not a tile")
    POSTS.clear()
    sx, sy, sw, sh = display._layout(W, H, 4)[1]
    send(pygame.MOUSEBUTTONDOWN, button=1, pos=(sx + sw // 2, sy + sh // 2), touch=False)
    check("a tap on the status strip switches nothing", POSTS == [], f"{POSTS}")
    send(pygame.KEYDOWN, key=pygame.K_4, mod=0, unicode="4", scancode=0)
    check("key 4 switches to computer 4", POSTS == ["/api/computer/4"], f"{POSTS}")

    print("\n[4] nothing is asserted while the daemon is unreachable")
    POSTS.clear()
    ALIVE["ok"] = False
    time.sleep(2.0)
    check("the offline banner is on screen", pixels(display._C_OFFLINE) > 100,
          f"{pixels(display._C_OFFLINE)} red samples")
    check("no tile stays lit", pixels(display._C_ACTIVE) == 0,
          f"{pixels(display._C_ACTIVE)} green samples — the tally is lying")
    send(pygame.MOUSEBUTTONDOWN, button=1, pos=centre(1), touch=False)
    check("a tap on a dead daemon is swallowed, not queued", POSTS == [], f"{POSTS}")
    ALIVE["ok"] = True
    time.sleep(1.5)
    check("the tally relights itself when the daemon returns", lit_slot() == 4,
          f"tile {lit_slot()} is green, daemon says 4")

    print("\n[5] a slow switch is acknowledged immediately")
    POSTS.clear()
    STATE["active_computer"] = 1
    # Wait for the screen to catch up: tapping the tile that is already lit is
    # confirmed on arrival, so there would be no outline to look for.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and lit_slot() != 1:
        time.sleep(0.05)
    SLOW_POST_S["s"] = 1.0
    pygame.event.post(pygame.event.Event(pygame.MOUSEBUTTONDOWN, button=1,
                                         pos=centre(4), touch=False))
    time.sleep(0.4)
    check("the tapped tile is outlined before the daemon answers",
          pixels(display._C_PENDING) > 10, f"{pixels(display._C_PENDING)} outline samples")
    time.sleep(2.0)
    check("the outline clears once the switch lands",
          pixels(display._C_PENDING) == 0 and POSTS == ["/api/computer/4"],
          f"{pixels(display._C_PENDING)} outline samples, {POSTS}")
    SLOW_POST_S["s"] = 0.0

    print("\n[6] quitting")
    send(pygame.KEYDOWN, key=pygame.K_ESCAPE, mod=0, unicode="\x1b", scancode=0)
    time.sleep(0.5)
    check("Escape exits the renderer", not ui.is_alive())

    print("\n[7] --read-only shows state and ignores input")
    POSTS.clear()
    ui = start(touch=False)
    send(pygame.MOUSEBUTTONDOWN, button=1, pos=centre(3), touch=False)
    send(pygame.KEYDOWN, key=pygame.K_2, mod=0, unicode="2", scancode=0)
    check("read-only ignores taps and 1-4", POSTS == [], f"{POSTS}")
    check("read-only still shows the active computer", lit_slot() == 4,
          f"tile {lit_slot()} is green, daemon says 4")
    send(pygame.KEYDOWN, key=pygame.K_q, mod=0, unicode="q", scancode=0)
    time.sleep(0.5)
    check("q exits the renderer", not ui.is_alive())

    print("\n" + "─" * 58)
    if _FAILED:
        print(f"\033[31mFAILED\033[0m  {len(_FAILED)} check(s) failed:")
        for name in _FAILED:
            print(f"         • {name}")
        return 1
    print("\033[32mOK\033[0m  all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
