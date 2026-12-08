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
  5. the bytes a paste puts on the wire decode back to the pasted text
  6. display.py's tally goes dark instead of lying when the daemon goes away
  7. a tap on a display tile really switches the computer
  8. the web UI follows the router across a watchdog restart
  9. a key held across a computer switch is released on the old computer
     without waiting for that switch's ZSA layer macro to finish
 10. _stop_all() completes without raising, so serial links get closed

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
from urllib.parse import quote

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

        print("\n[5] a paste puts the right bytes on the wire")
        # POST /api/paste is the one type_text() consumer that is already
        # documented and screenshotted publicly, so its keycodes ship visible to
        # users. Nothing on an x86 host can prove a keystroke physically lands,
        # but swapping in a capturing sink proves the bytes handed to the CH552T
        # decode back to exactly what was pasted — leaving only the serial link
        # itself unverified.
        from hid_writer import NULL_KEYBOARD, ReportType
        from web_ui import CHAR_MAP

        captured: list[tuple[int, str, bytes]] = []

        def capture_sink(computer_id, rtype, data):
            captured.append((computer_id, rtype, bytes(data)))
            return True

        daemon._router.set_usb_sink(capture_sink)
        sample = "Hello, World! user@example.com #1\n"
        _, wire = api("/api/paste", "POST", {"text": sample}, timeout=60)

        reverse = {v: k for k, v in CHAR_MAP.items()}
        downs = [d for _, rt, d in captured
                 if rt == ReportType.KEYBOARD and d != NULL_KEYBOARD]
        decoded = "".join(reverse.get((d[2], d[0]), "�") for d in downs)
        c.check("pasted text decodes back byte-for-byte off the wire",
                decoded == sample,
                f"got {decoded!r}, expected {sample!r}")
        c.check("every key-down is followed by a key-up",
                [d for _, rt, d in captured if rt == ReportType.KEYBOARD].count(
                    NULL_KEYBOARD) == len(downs),
                "unbalanced reports — keys would stick on the target")
        c.check("all keystrokes go to the active computer",
                {cid for cid, _, _ in captured} == {daemon._router.snapshot()[0]},
                f"sprayed across computers {sorted({cid for cid, _, _ in captured})}")
        c.check("a delivering sink reports sent, not dropped",
                wire.get("sent") == len(downs) and "error" not in wire,
                f"got {wire}")
        # '\n' maps to Enter (0x28): a trailing newline submits on the target.
        c.check("trailing newline is sent as Enter",
                bool(downs) and downs[-1][2] == 0x28,
                f"last keycode 0x{downs[-1][2]:02x}" if downs else "no keystrokes")

        print("\n[6] the tally goes dark when the daemon goes away")
        # display.py used to redraw only on a changed, non-None payload: a
        # daemon that was never up left a black screen, and a daemon that died
        # left the last good frame on screen forever — a tally confidently
        # showing "PC N active" in green on a dead box.
        import display

        active_now = daemon._router.snapshot()[0]
        live = display.StatusPoller("127.0.0.1", port, interval=0.05,
                                    timeout=0.5, grace=0.4).start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and live.snapshot()[1] != display.LINK_ONLINE:
                time.sleep(0.02)
            online = display._view(*live.snapshot())
            c.check("poller reads the live daemon as ONLINE",
                    online["link"] == display.LINK_ONLINE
                    and online["active"] == active_now,
                    f"got {online}, router says active={active_now}")
        finally:
            live.stop()

        dead = display.StatusPoller("127.0.0.1", _free_port(), interval=0.05,
                                    timeout=0.5, grace=0.4).start()
        try:
            time.sleep(0.3)
            boot = display._view(*dead.snapshot())
            c.check("daemon unreachable at startup -> CONNECTING, not a blank frame",
                    boot["link"] == display.LINK_CONNECTING and boot["active"] == 0,
                    f"got {boot}")
        finally:
            dead.stop()

        # Mid-run loss: serve a real status payload, then kill the server.
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class _Status(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"active_computer": 2, "input_mode": "usb",
                                   "output_mode": "usb"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        stub_port = _free_port()
        stub = HTTPServer(("127.0.0.1", stub_port), _Status)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        watch = display.StatusPoller("127.0.0.1", stub_port, interval=0.05,
                                     timeout=0.5, grace=0.4).start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and watch.snapshot()[1] != display.LINK_ONLINE:
                time.sleep(0.02)
            lit = display._view(*watch.snapshot())
            c.check("tally asserts the active computer while ONLINE",
                    lit["link"] == display.LINK_ONLINE and lit["active"] == 2,
                    f"got {lit}")

            stub.shutdown()
            stub.server_close()

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and watch.snapshot()[1] != display.LINK_OFFLINE:
                time.sleep(0.02)
            gone = display._view(*watch.snapshot())
            c.check("daemon lost mid-run -> OFFLINE banner within the grace window",
                    gone["link"] == display.LINK_OFFLINE,
                    f"still {gone['link']} after 5 s with the server down")
            c.check("a dead daemon never keeps asserting a stale active computer",
                    gone["active"] == 0,
                    f"still showing PC {gone['active']} — the tally is lying")
        finally:
            watch.stop()

        # DISPLAY_POLL_MS = 0 reached clock.tick(1000 / _POLL_MS) and raised.
        saved_poll = display._POLL_MS
        try:
            display._POLL_MS = 0
            c.check("DISPLAY_POLL_MS = 0 does not divide by zero",
                    display._poll_interval_s() > 0,
                    "poll interval did not fall back to a sane default")
        finally:
            display._POLL_MS = saved_poll

        print("\n[7] a tap on a display tile switches the computer")
        # The README has promised one-tap switching since before display.py
        # existed, and the first implementation was read-only. These checks
        # are HTTP and geometry only — no pygame, so they run on any host;
        # the event wiring is exercised separately under SDL's dummy driver.
        tiles, strip = display._layout(480, 320, 4)
        centres = {slot: (x + w // 2, y + h // 2) for slot, (x, y, w, h) in tiles}
        c.check("every drawn tile hit-tests back to its own computer",
                all(display._hit_slot(p, tiles) == s for s, p in centres.items()),
                f"{[(s, display._hit_slot(p, tiles)) for s, p in centres.items()]}")
        sx, sy, sw, sh = strip
        c.check("a tap on the status strip switches nothing",
                display._hit_slot((sx + sw // 2, sy + sh // 2), tiles) == 0,
                "the strip overlaps a tile — taps near the bottom would switch")

        start = daemon._router.snapshot()[0]
        target = 3 if start != 3 else 2
        switcher = display.Switcher("127.0.0.1", port)
        c.check("tapping a tile is accepted", switcher.request(target))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and daemon._router.snapshot()[0] != target:
            time.sleep(0.02)
        c.check("the tap reaches the router, not just the UI",
                daemon._router.snapshot()[0] == target,
                f"router still on {daemon._router.snapshot()[0]}, wanted {target}")
        c.check("the pending marker clears once the switch is confirmed",
                switcher.pending(target) == 0,
                "a tapped tile would stay outlined after the daemon obeyed")
        c.check("an out-of-range tap is refused",
                not switcher.request(0) and not switcher.request(99),
                "display.py would POST /api/computer/99")

        # A row of impatient taps must not queue up switches that then play
        # out one by one after the operator has stopped pressing.
        slow = display.Switcher("127.0.0.1", _free_port(), timeout=2.0)
        c.check("a second tap while one is in flight is dropped",
                slow.request(1) and not slow.request(2),
                "taps queue up — the box would walk through computers")

        print("\n[8] web UI follows the router across a watchdog restart")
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

        # ── 9. a held key comes up on the computer being left ───────────────
        # 70e10ae (DVI-11/12/14/15) releases the old computer's keys on every
        # switch, so a key the operator is physically holding does not latch
        # on the machine being left. A ZSA layer macro sleeps
        # MACRO_KEY_HOLD_S + MACRO_KEY_GAP_S per step; running it before that
        # release defers the release by the whole macro, and stalls the GPIO
        # watcher or web handler that called select_computer (DVIAA-4631).
        print("\n[9] a held key is released without waiting for the ZSA macro")
        from hid_writer import NULL_KEYBOARD, ReportType

        sent: list = []
        sent_lock = threading.Lock()

        def rec_sink(computer, rtype, data):
            with sent_lock:
                sent.append((computer, rtype, bytes(data)))
            return True

        def macro_keys(reports, computer):
            """Macro keystrokes seen by *computer* — not the null release reports."""
            return [d for comp, rtype, d in reports
                    if comp == computer and rtype == ReportType.KEYBOARD
                    and d != NULL_KEYBOARD]

        steps = [bytes([0x00, 0x00, 0x1e + i, 0, 0, 0, 0, 0]) for i in range(6)]
        macro_s = len(steps) * (config.MACRO_KEY_HOLD_S + config.MACRO_KEY_GAP_S)
        prev_zsa = dict(config.ZSA_LAYER_MACROS)
        config.MACROS["smoke_zsa_layer"] = steps
        for slot in (2, 3, 4):
            config.ZSA_LAYER_MACROS[slot] = "smoke_zsa_layer"
        r = Router()
        r.set_usb_sink(rec_sink)
        r.start()
        try:
            t0 = time.monotonic()
            r.select_computer(2)
            elapsed = time.monotonic() - t0
            c.check("select_computer does not block for the macro",
                    elapsed < macro_s / 2,
                    f"took {elapsed * 1000:.0f} ms of a {macro_s * 1000:.0f} ms "
                    "macro — the calling GPIO/web thread is stalled")
            c.check("the macro finishes in the background",
                    r.wait_for_macros(macro_s * 4 + 2), "macro never completed")
            with sent_lock:
                done = list(sent)

            # The acceptance criterion is an ordering one, not just "it
            # happened eventually": the null report that lifts a held key off
            # computer 1 has to be on the wire before the first macro step.
            released = [i for i, (comp, rtype, data) in enumerate(done)
                        if comp == 1 and rtype == ReportType.KEYBOARD
                        and data == NULL_KEYBOARD]
            first_step = [i for i, (comp, rtype, data) in enumerate(done)
                          if comp == 2 and rtype == ReportType.KEYBOARD
                          and data != NULL_KEYBOARD]
            c.check("the old computer's keys are released before the macro starts",
                    bool(released) and bool(first_step)
                    and released[0] < first_step[0],
                    f"release at index {released or '—'}, first macro step at "
                    f"{first_step or '—'} — a held key stays latched on "
                    f"computer 1 for the macro's {macro_s * 1000:.0f} ms")
            c.check("every macro step reaches the new computer",
                    macro_keys(done, 2) == steps,
                    "the new computer did not get the full layer macro")

            # Presses that arrive faster than macros drain must not leave the
            # box replaying layer macros at computers the operator has left.
            with sent_lock:
                sent.clear()
            r.select_computer(3)
            # The worker is now provably mid-macro: one step alone takes
            # MACRO_KEY_HOLD_S, and the macro is six steps long. So the
            # switches below queue up behind it rather than racing it.
            time.sleep(config.MACRO_KEY_HOLD_S)
            r.select_computer(4)
            r.select_computer(2)
            drained = r.wait_for_macros(macro_s * 6 + 2)
            with sent_lock:
                tail = list(sent)
            c.check("macros for computers the operator already left are dropped",
                    drained and not macro_keys(tail, 4),
                    "computer 4 got a layer macro after the switch moved past it")
            c.check("the computer the operator landed on still gets its macro",
                    macro_keys(tail, 2) == steps,
                    "the final switch's layer macro was dropped too")
        finally:
            r.stop()
            config.ZSA_LAYER_MACROS.clear()
            config.ZSA_LAYER_MACROS.update(prev_zsa)
            config.MACROS.pop("smoke_zsa_layer", None)

        # ── 10. the panel is not handed to the whole network ────────────────
        # Every endpoint here types on the attached computers, so "can reach
        # the port" must not mean "can use it". Two halves: the daemon refuses
        # to publish itself unauthenticated, and a configured token is
        # actually enforced — including on the POSTs that change state.
        print("\n[10] access control")
        import web_ui

        c.check("0.0.0.0 is not treated as loopback",
                not web_ui.is_loopback_host("0.0.0.0")
                and not web_ui.is_loopback_host("::"),
                "a wildcard bind would be mistaken for local-only")
        c.check("127.0.0.1 and ::1 are loopback",
                web_ui.is_loopback_host("127.0.0.1")
                and web_ui.is_loopback_host("::1"),
                "the default host would be refused")
        c.check("loopback with no token is allowed",
                web_ui.bind_refusal("127.0.0.1", "") is None)
        c.check("LAN with no token is refused",
                web_ui.bind_refusal("0.0.0.0", "") is not None,
                "unauthenticated keystroke injection would bind the LAN")
        c.check("LAN with a token is allowed",
                web_ui.bind_refusal("0.0.0.0", "s3cret") is None)

        allow = getattr(config, "WEB_UI_ALLOW_UNAUTHENTICATED_LAN", False)
        config.WEB_UI_ALLOW_UNAUTHENTICATED_LAN = True
        try:
            c.check("the explicit opt-out still works",
                    web_ui.bind_refusal("0.0.0.0", "") is None,
                    "an operator who sets the escape hatch loses the panel")
        finally:
            config.WEB_UI_ALLOW_UNAUTHENTICATED_LAN = allow

        # A daemon configured the unsafe way must come up WITHOUT the panel,
        # rather than either crashing or serving it anyway.
        prev_host, prev_token = config.WEB_UI_HOST, config.WEB_UI_AUTH_TOKEN
        config.WEB_UI_HOST, config.WEB_UI_AUTH_TOKEN = "0.0.0.0", ""
        refused = web_ui.WebUIServer(daemon._router)
        try:
            refused.start()
            c.check("daemon declines to serve 0.0.0.0 unauthenticated",
                    refused._server is None,
                    "the panel bound the LAN with no token")
        finally:
            refused.stop()
            config.WEB_UI_HOST, config.WEB_UI_AUTH_TOKEN = prev_host, prev_token

        # Now a correctly configured authenticated server, on its own port.
        # A space in the token keeps the ?token= path honest: it has to be
        # percent-encoded on the way out and decoded on the way back in.
        token = "sm0ke t0ken ABC123"
        auth_port = _free_port()
        config.WEB_UI_PORT, config.WEB_UI_AUTH_TOKEN = auth_port, token
        guarded = web_ui.WebUIServer(daemon._router)
        try:
            guarded.start()
            c.check("authenticated server binds", guarded._server is not None)

            gbase = f"http://127.0.0.1:{auth_port}"

            def gcall(path, method="GET", headers=None):
                req = urllib.request.Request(gbase + path, method=method,
                                             headers=headers or {})
                try:
                    with urllib.request.urlopen(req, timeout=15) as r:
                        return r.status, r.read()
                except urllib.error.HTTPError as e:
                    return e.code, e.read()

            code, _ = gcall("/api/status")
            c.check("no token -> 401", code == 401, f"got {code}")
            code, _ = gcall("/api/status", headers={"X-Auth-Token": "wrong"})
            c.check("wrong token -> 401", code == 401, f"got {code}")

            for label, path, headers in (
                ("X-Auth-Token header", "/api/status", {"X-Auth-Token": token}),
                ("Authorization: Bearer", "/api/status",
                 {"Authorization": f"Bearer {token}"}),
                ("?token= query", f"/api/status?token={quote(token)}", None),
            ):
                code, _ = gcall(path, headers=headers)
                c.check(f"{label} -> 200", code == 200, f"got {code}")

            # The query form has to survive routing: matching on the raw path
            # would 404 every endpoint the moment a token was appended.
            code, body = gcall(f"/?token={quote(token)}")
            c.check("the panel itself serves with ?token=",
                    code == 200 and b"Active Computer" in body, f"got {code}")

            # The one that actually matters: a refused POST must not have
            # already moved the router on its way to the 401.
            daemon._router.select_computer(1)
            code, _ = gcall("/api/computer/3", method="POST")
            c.check("unauthenticated POST -> 401", code == 401, f"got {code}")
            c.check("a refused POST changes nothing",
                    daemon._router.snapshot()[0] == 1,
                    f"active computer moved to {daemon._router.snapshot()[0]}")

            code, _ = gcall("/api/computer/3", method="POST",
                            headers={"X-Auth-Token": token})
            c.check("an authenticated POST still works",
                    code == 200 and daemon._router.snapshot()[0] == 3,
                    f"got {code}, active={daemon._router.snapshot()[0]}")

            # The touchscreen must survive the token being turned on. It is
            # the one client that cannot be re-pointed by hand, and a tally
            # that goes dark because the daemon started requiring auth would
            # read as a dead box.
            import display

            # display.py reads config once, at import, so this test has to
            # stand in for "config.py already held the token when the tally
            # started" — which is the normal case on the Pi.
            prev_display_token = display._WEB_TOKEN
            display._WEB_TOKEN = token
            tallies = (
                ("display.py polls a guarded daemon", token),
                # token=None is the on-Pi path: no --token, no extra setup,
                # the secret comes from the same config.py as the daemon.
                ("display.py picks the token up from config.py", None),
            )
            for label, tok in tallies:
                poll = display.StatusPoller("127.0.0.1", auth_port, interval=0.05,
                                            timeout=0.5, grace=0.4,
                                            token=tok).start()
                try:
                    deadline = time.monotonic() + 5
                    while (time.monotonic() < deadline
                           and poll.snapshot()[1] != display.LINK_ONLINE):
                        time.sleep(0.02)
                    c.check(label, poll.snapshot()[1] == display.LINK_ONLINE,
                            f"link={poll.snapshot()[1]} — a 401 reads as OFFLINE")
                finally:
                    poll.stop()

            notok = display.StatusPoller("127.0.0.1", auth_port, interval=0.05,
                                         timeout=0.5, grace=0.4, token="").start()
            try:
                time.sleep(0.5)
                c.check("a tally with no token reads OFFLINE, not stale state",
                        notok.snapshot()[0] is None
                        or notok.snapshot()[1] != display.LINK_ONLINE,
                        "a 401 was mistaken for a working link")
            finally:
                notok.stop()
                display._WEB_TOKEN = prev_display_token

            # The token reaches the browser inside a <script> block.
            html = web_ui._render_html('</script><img src=x onerror=alert(1)>')
            c.check("a token cannot break out of the <script> element",
                    "</script><img" not in html,
                    "token is interpolated into the page unescaped")
        finally:
            guarded.stop()
            config.WEB_UI_PORT, config.WEB_UI_AUTH_TOKEN = port, prev_token

    finally:
        print("\n[11] clean shutdown")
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
