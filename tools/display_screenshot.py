#!/usr/bin/env python3
"""display_screenshot.py — render docs/screenshot-display.png from display.py.

The screenshot in the README used to be a mock-up of a program nobody wrote: a
tkinter window with INPUT/OUTPUT button rows and a ZSA Keymapp launcher, none of
which display.py has. Rather than redraw it by hand and let it rot again, this
runs the real renderer headless against a stub /api/status and photographs the
window. If display.py changes, re-run this and the docs follow.

Usage:
  python3 tools/display_screenshot.py [--out docs/screenshot-display.png]
                                      [--active 2] [--link online|connecting|offline]
                                      [--width 960] [--height 640]

Needs pygame on the machine generating the docs (not on the Pi).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(_ROOT, "docs",
                                                  "screenshot-display.png"))
    ap.add_argument("--active", type=int, default=2)
    ap.add_argument("--link", default="online",
                    choices=["online", "connecting", "offline"])
    ap.add_argument("--width", type=int, default=960)
    ap.add_argument("--height", type=int, default=640)
    args = ap.parse_args()

    # Headless: no X server, no sound card, no window on anyone's desktop.
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

    # "offline" means the link was up and went away, so that run starts served.
    serving = args.link != "connecting"
    state = {"active_computer": args.active,
             "input_mode": "usb", "output_mode": "bt"}

    class _Status(BaseHTTPRequestHandler):
        def do_GET(self):
            if not serving:
                self.send_response(503)
                self.end_headers()
                return
            body = json.dumps(state).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Status)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    import pygame
    import display

    display._WIDTH, display._HEIGHT = args.width, args.height

    renderer = threading.Thread(
        target=display._run_pygame, args=("127.0.0.1", port),
        kwargs={"fullscreen": False}, daemon=True)
    renderer.start()

    # Let the poller reach (or fail to reach) the stub and the frame settle.
    if args.link == "offline":
        time.sleep(2.0)           # go ONLINE first, then lose the daemon
        serving = False
        time.sleep(3.0)
    elif args.link == "connecting":
        serving = False
        time.sleep(1.5)
    else:
        time.sleep(1.5)

    surface = pygame.display.get_surface()
    if surface is None:
        print("renderer never opened a window", file=sys.stderr)
        return 1
    pygame.image.save(surface, args.out)

    pygame.event.post(pygame.event.Event(pygame.QUIT))
    renderer.join(timeout=2)
    print(f"wrote {args.out} ({args.width}×{args.height}, link={args.link}, "
          f"active={args.active if args.link == 'online' else 'none'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
