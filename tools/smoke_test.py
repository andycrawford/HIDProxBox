#!/usr/bin/env python3
"""
smoke_test.py — boot-level regression test for the HIDProxBox daemon.

Why this exists
───────────────
web_ui.py shipped, was reviewed, merged, documented in the README and
screenshotted — and was dead for eight months because daemon.py never
constructed WebUIServer. Nothing in the pipeline noticed, because every test
built WebUIServer directly instead of booting the daemon.

So this test boots the *real* HIDProxDaemon and talks to it over TCP. It
asserts the things that were silently false:

  1. the daemon starts the web UI and it binds a port
  2. GET /api/status returns 200 (display.py depends on this)
  3. every control endpoint actually mutates router state
  4. a long paste does not stall concurrent status polls
  5. the web UI follows the router across a watchdog restart
  6. _stop_all() completes without raising, so serial links get closed

It runs anywhere — no Pi, no CH552T, no Bluetooth. The hardware subsystems
degrade to no-ops when their dependencies are absent, which is exactly the
state this asserts the daemon survives.

Usage
─────
  python3 tools/smoke_test.py            # exits 0 pass / 1 fail
  python3 tools/smoke_test.py --verbose  # show daemon logs
"""

import argparse
import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Checks:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        if ok:
            self.passed += 1
            print(f"  \033[32mPASS\033[0m  {name}")
        else:
            self.failed.append(name)
            print(f"  \033[31mFAIL\033[0m  {name}" + (f" — {detail}" if detail else ""))
        return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.ERROR,
        stream=sys.stdout,
        format="       %(levelname)-7s %(name)-11s %(message)s",
    )

    import config

    port = _free_port()
    config.WEB_UI_PORT = port
    config.WEB_UI_HOST = "127.0.0.1"
    config.PID_FILE = "/tmp/hidproxbox-smoke.pid"
    config.LOG_FILE = "/tmp/hidproxbox-smoke.log"

    from daemon import HIDProxDaemon
    from router import Router

    base = f"http://127.0.0.1:{port}"
    c = Checks()

    def call(path, method="GET", body=None, timeout=15):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            base + path, method=method, data=data,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def api(path, method="GET", body=None, timeout=15):
        status, raw = call(path, method, body, timeout)
        return status, json.loads(raw or b"{}")

    print(f"\nBooting HIDProxDaemon (web UI on 127.0.0.1:{port})…\n")
    daemon = HIDProxDaemon()

    print("[1] daemon boot + web UI reachable")
    c.check("WebUIServer constructed by daemon", daemon._web_ui is not None,
            "config.WEB_UI_ENABLED is False?")
    daemon._start_all()
    c.check("web UI bound a port", daemon._web_ui._server is not None,
            "bind failed — port in use?")

    try:
        status, state = api("/api/status")
        c.check("GET /api/status -> 200", status == 200, f"got {status}")
        c.check("status payload has all three fields",
                {"active_computer", "input_mode", "output_mode"} <= set(state),
                f"got keys {sorted(state)}")

        html_status, html = call("/")
        c.check("GET / serves the control panel",
                html_status == 200 and b"Active Computer" in html,
                f"status={html_status} len={len(html)}")

        print("\n[2] control endpoints mutate router state")
        _, s3 = api("/api/computer/3", "POST")
        c.check("POST /api/computer/3 selects computer 3",
                s3.get("active_computer") == 3 and daemon._router.snapshot()[0] == 3,
                f"api={s3.get('active_computer')} router={daemon._router.snapshot()[0]}")

        before = daemon._router.snapshot()[1]
        _, si = api("/api/input/toggle", "POST")
        c.check("POST /api/input/toggle flips input mode",
                daemon._router.snapshot()[1] != before,
                f"stayed {before}")

        before_o = daemon._router.snapshot()[2]
        api("/api/output/toggle", "POST")
        c.check("POST /api/output/toggle flips output mode",
                daemon._router.snapshot()[2] != before_o,
                f"stayed {before_o}")

        api("/api/output/toggle", "POST")  # back to USB for the paste test

        c.check("unknown path -> 404", call("/api/nope", "POST")[0] == 404)
        c.check("paste without body -> 400", api("/api/paste", "POST")[0] == 400)

        print("\n[3] a long paste does not stall status polls")
        # Regression: the single-threaded HTTPServer queued every request behind
        # an in-flight paste. At 70 ms/char a full-size paste froze the panel and
        # display.py for over two minutes.
        text = "the quick brown fox jumps over the lazy dog"
        latencies: list[float] = []
        stop = threading.Event()

        def poll():
            while not stop.is_set():
                t0 = time.monotonic()
                try:
                    call("/api/status", timeout=5)
                    latencies.append(time.monotonic() - t0)
                except Exception:
                    latencies.append(float("inf"))
                time.sleep(0.05)

        t = threading.Thread(target=poll, daemon=True)
        t.start()
        t0 = time.monotonic()
        api("/api/paste", "POST", {"text": text}, timeout=60)
        paste_s = time.monotonic() - t0
        stop.set()
        t.join(timeout=5)

        worst = max(latencies) if latencies else float("inf")
        c.check("paste blocks its own request (expected)", paste_s > 1.0,
                f"{paste_s:.2f}s — timing config changed?")
        # display.py polls with a 0.5 s timeout; stay well inside it.
        c.check(f"concurrent /api/status stays responsive (worst {worst*1000:.0f} ms)",
                worst < 0.5,
                f"{worst:.2f}s during a {paste_s:.2f}s paste — server is serialising")

        print("\n[4] paste reports failure instead of false success")
        # With no CH552T attached every keystroke is dropped. The UI must not
        # show a green "sent N chars" for a paste that never left the box.
        _, paste_res = api("/api/paste", "POST", {"text": "hi"}, timeout=30)
        if daemon._writer._links and any(
            l._serial for l in daemon._writer._links.values()
        ):
            print("       (CH552T links are open — skipping dropped-paste assertion)")
            c.passed += 1
        else:
            c.check("paste with no CH552T link reports an error",
                    "error" in paste_res and paste_res.get("sent") == 0,
                    f"got {paste_res}")

        print("\n[5] web UI follows the router across a watchdog restart")
        # The watchdog replaces the Router object if its thread dies. Anything
        # still holding the old one goes silently stale.
        old = daemon._router
        old.stop()
        time.sleep(0.2)
        new = Router()
        daemon._wire_router(new)
        new.start()
        daemon._router = new
        daemon._gpio._router = new
        rebind = getattr(daemon._web_ui, "set_router", None) if daemon._web_ui else None
        if rebind is None:
            c.check("UI reads the restarted router, not the dead one", False,
                    "WebUIServer has no set_router() — UI cannot follow a restart")
        else:
            rebind(new)
            new.select_computer(4)
            _, after = api("/api/status")
            c.check("UI reads the restarted router, not the dead one",
                    after.get("active_computer") == 4,
                    f"got {after.get('active_computer')}, expected 4 (stale router)")

    finally:
        print("\n[6] clean shutdown")
        try:
            daemon._stop_all()
            c.check("_stop_all() completes without raising", True)
        except Exception as exc:
            c.check("_stop_all() completes without raising", False,
                    f"{type(exc).__name__}: {exc}")

    total = c.passed + len(c.failed)
    print(f"\n{'─' * 58}")
    if c.failed:
        print(f"\033[31mFAILED\033[0m  {len(c.failed)}/{total} checks failed:")
        for name in c.failed:
            print(f"         • {name}")
        return 1
    print(f"\033[32mOK\033[0m  all {total} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
