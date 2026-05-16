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

# ---------------------------------------------------------------------------
# State fetch
# ---------------------------------------------------------------------------

def _fetch_status(host: str, port: int) -> dict | None:
    url = f"http://{host}:{port}/api/status"
    try:
        with urllib.request.urlopen(url, timeout=0.5) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Pygame renderer
# ---------------------------------------------------------------------------

def _run_pygame(host: str, port: int) -> None:
    pygame.init()
    flags = pygame.FULLSCREEN if _FULLSCREEN else 0
    screen = pygame.display.set_mode((_WIDTH, _HEIGHT), flags)
    pygame.display.set_caption("HIDProxBox")
    clock = pygame.time.Clock()

    font_big   = pygame.font.SysFont(None, int(_HEIGHT * 0.22))
    font_small = pygame.font.SysFont(None, int(_HEIGHT * 0.10))

    state: dict = {}

    def draw(s: dict) -> None:
        screen.fill(_C_BG)
        active = s.get("active_computer", 0)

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

        # ── Mode strip ──────────────────────────────────────────────────────
        strip_y = y_tile + tile_h + pad
        strip_h = _HEIGHT - strip_y - pad
        pygame.draw.rect(screen, _C_MODE_BG,
                         (pad, strip_y, _WIDTH - 2 * pad, strip_h), border_radius=8)

        in_mode  = s.get("input_mode",  "?")
        out_mode = s.get("output_mode", "?")
        label    = f"IN: {in_mode.upper()}   OUT: {out_mode.upper()}"
        surf = font_small.render(label, True, _C_LABEL)
        screen.blit(surf, surf.get_rect(
            center=(pad + (_WIDTH - 2 * pad) // 2, strip_y + strip_h // 2)))

        pygame.display.flip()

    draw({})  # blank initial frame

    while True:
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                pygame.quit()
                return
            if event.type == pygame.KEYDOWN and event.key == pygame.K_q:
                pygame.quit()
                return

        new_state = _fetch_status(host, port)
        if new_state is not None and new_state != state:
            state = new_state
            draw(state)

        clock.tick(1000 / _POLL_MS)


# ---------------------------------------------------------------------------
# Curses renderer
# ---------------------------------------------------------------------------

def _run_curses(host: str, port: int) -> None:  # pragma: no cover
    def _inner(stdscr) -> None:
        _curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(int(_POLL_MS))

        _curses.start_color()
        _curses.init_pair(1, _curses.COLOR_GREEN,  _curses.COLOR_BLACK)
        _curses.init_pair(2, _curses.COLOR_WHITE,  _curses.COLOR_BLACK)
        _curses.init_pair(3, _curses.COLOR_CYAN,   _curses.COLOR_BLACK)
        _curses.init_pair(4, _curses.COLOR_BLACK,  _curses.COLOR_GREEN)

        state: dict = {}

        while True:
            ch = stdscr.getch()
            if ch in (ord('q'), ord('Q'), 27):
                break

            new_state = _fetch_status(host, port)
            if new_state is None:
                stdscr.clear()
                stdscr.addstr(0, 0, "Connecting to HIDProxBox…",
                              _curses.color_pair(2))
                stdscr.refresh()
                time.sleep(_POLL_MS / 1000)
                continue

            if new_state == state:
                continue
            state = new_state

            stdscr.clear()
            h, w = stdscr.getmaxyx()
            active = state.get("active_computer", 0)

            # Title
            title = "HIDProxBox Tally"
            stdscr.addstr(0, max(0, (w - len(title)) // 2), title,
                          _curses.color_pair(3) | _curses.A_BOLD)

            # Computer slots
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

            # Mode line
            in_mode  = state.get("input_mode",  "?")
            out_mode = state.get("output_mode", "?")
            mode_str = f"IN: {in_mode.upper()}  OUT: {out_mode.upper()}"
            stdscr.addstr(min(_NUM_SLOTS + 3, h - 1), 2, mode_str,
                          _curses.color_pair(3))

            stdscr.refresh()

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
        _run_curses(host, port)
    else:
        _run_pygame(host, port)


if __name__ == "__main__":
    main()
