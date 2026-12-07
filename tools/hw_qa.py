#!/usr/bin/env python3
"""
hw_qa.py — on-device QA for the HIDProxBox web UI (DVIAA-1475).

Run this ON THE PI, against a running daemon. It automates every check that
can be made from software and prompts you for the ones that need eyes on a
target computer. It prints a pass/fail transcript you can paste into the
ticket.

What it cannot do for you: confirm that keystrokes physically arrive. The box
can believe it sent a report that the CH552T never put on the wire, so a human
has to watch a real screen for the switching and paste checks.

Usage
─────
  python3 tools/hw_qa.py                      # against 127.0.0.1:8080
  python3 tools/hw_qa.py --host 10.0.0.42     # against another box
  python3 tools/hw_qa.py --non-interactive    # automated checks only

Before running, open a text editor on each target computer you want to test
and leave the cursor in it.
"""

import argparse
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

PASS, FAIL, SKIP, MANUAL = "PASS", "FAIL", "SKIP", "MANUAL"
_COLOR = {PASS: "\033[32m", FAIL: "\033[31m", SKIP: "\033[33m", MANUAL: "\033[36m"}

results: list[tuple[str, str, str]] = []


def record(status: str, name: str, detail: str = "") -> None:
    results.append((status, name, detail))
    print(f"  {_COLOR[status]}{status:6}\033[0m {name}" + (f" — {detail}" if detail else ""))


def ask(question: str, interactive: bool) -> bool | None:
    if not interactive:
        return None
    while True:
        reply = input(f"      \033[36m?\033[0m {question} [y/n/s=skip] ").strip().lower()
        if reply in ("y", "yes"):
            return True
        if reply in ("n", "no"):
            return False
        if reply in ("s", "skip"):
            return None


class Client:
    def __init__(self, host: str, port: int) -> None:
        self.base = f"http://{host}:{port}"

    def call(self, path, method="GET", body=None, timeout=20):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, method=method, data=data,
            headers={"Content-Type": "application/json"} if data else {},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()

    def api(self, path, method="GET", body=None, timeout=20):
        status, raw = self.call(path, method, body, timeout)
        return status, json.loads(raw or b"{}")


def lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--non-interactive", action="store_true")
    args = ap.parse_args()
    interactive = not args.non_interactive
    c = Client(args.host, args.port)

    print(f"\nHIDProxBox web UI — hardware QA  ({c.base})\n")

    # ── 1. daemon is up and serving ──────────────────────────────────────────
    print("[1] daemon + web UI")
    try:
        status, state = c.api("/api/status", timeout=5)
        record(PASS if status == 200 else FAIL, "GET /api/status returns 200",
               f"status={status}")
        print(f"      state: {state}")
    except (urllib.error.URLError, OSError) as exc:
        record(FAIL, "GET /api/status returns 200", f"{type(exc).__name__}: {exc}")
        print("\n  The daemon is not serving. Check:")
        print("    systemctl status hidproxbox")
        print("    journalctl -u hidproxbox -n 50 | grep -i 'webui\\|web_ui'")
        print("  Expect 'Starting WebUI…' then 'WebUI listening on http://0.0.0.0:8080/'.")
        print("  'cannot bind' means something else holds the port: ss -ltnp | grep 8080")
        return 1

    try:
        out = subprocess.run(
            ["journalctl", "-u", "hidproxbox", "-n", "200", "--no-pager"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        if "WebUI listening on" in out:
            record(PASS, "log shows 'WebUI listening on'")
        elif out.strip():
            record(FAIL, "log shows 'WebUI listening on'", "line absent from last 200 entries")
        else:
            record(SKIP, "log shows 'WebUI listening on'", "no journal output")
    except (OSError, subprocess.SubprocessError) as exc:
        record(SKIP, "log shows 'WebUI listening on'", f"journalctl unavailable: {exc}")

    ip = lan_ip()
    if ip and args.host in ("127.0.0.1", "localhost"):
        try:
            Client(ip, args.port).api("/api/status", timeout=5)
            record(PASS, f"reachable over LAN at http://{ip}:{args.port}/")
        except (urllib.error.URLError, OSError) as exc:
            record(FAIL, f"reachable over LAN at http://{ip}:{args.port}/",
                   f"{exc} — WEB_UI_HOST must be 0.0.0.0, and check the firewall")
    print(f"\n      Open http://{ip or args.host}:{args.port}/ on a phone and a desktop now.")
    if interactive:
        if ask("Panel loads and lays out correctly on a phone?", interactive):
            record(PASS, "panel renders on mobile")
        else:
            record(FAIL, "panel renders on mobile")
        if ask("Panel loads and lays out correctly on a desktop browser?", interactive):
            record(PASS, "panel renders on desktop")
        else:
            record(FAIL, "panel renders on desktop")

    # ── 2. computer switching ────────────────────────────────────────────────
    print("\n[2] computer switching (1–4)")
    for n in (1, 2, 3, 4):
        try:
            _, s = c.api(f"/api/computer/{n}", "POST")
            ok = s.get("active_computer") == n
            record(PASS if ok else FAIL, f"POST /api/computer/{n} reports active={n}",
                   "" if ok else f"got {s.get('active_computer')}")
        except (urllib.error.URLError, OSError) as exc:
            record(FAIL, f"POST /api/computer/{n}", str(exc))
            continue
        if interactive:
            time.sleep(0.3)
            verdict = ask(f"Computer {n}: is its CH552T indicator LED lit, "
                          f"and do keystrokes land there?", interactive)
            if verdict is True:
                record(PASS, f"computer {n} physically receives input")
            elif verdict is False:
                record(FAIL, f"computer {n} physically receives input")
            else:
                record(SKIP, f"computer {n} physically receives input")

    # ── 3. input / output mode ───────────────────────────────────────────────
    print("\n[3] input / output mode toggles")
    for label, path, key in (
        ("input", "/api/input/toggle", "input_mode"),
        ("output", "/api/output/toggle", "output_mode"),
    ):
        try:
            _, before = c.api("/api/status")
            _, after = c.api(path, "POST")
            flipped = before.get(key) != after.get(key)
            record(PASS if flipped else FAIL, f"{label} mode toggles",
                   f"{before.get(key)} -> {after.get(key)}")
            if interactive:
                v = ask(f"Panel shows {label} mode = {after.get(key)}, and "
                        f"{'keystrokes still route correctly' if label == 'output' else 'input still works'}?",
                        interactive)
                record(PASS if v else (SKIP if v is None else FAIL),
                       f"{label} mode change works end to end")
            # restore
            c.api(path, "POST")
        except (urllib.error.URLError, OSError) as exc:
            record(FAIL, f"{label} mode toggles", str(exc))

    # ── 4. display.py (touchscreen) ──────────────────────────────────────────
    print("\n[4] touchscreen (display.py)")
    try:
        out = subprocess.run(
            ["systemctl", "is-active", "hidproxbox-display"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        record(PASS if out == "active" else FAIL,
               "hidproxbox-display service is active", f"is-active={out or 'unknown'}")
    except (OSError, subprocess.SubprocessError) as exc:
        record(SKIP, "hidproxbox-display service is active", str(exc))
    if interactive:
        v = ask("Touchscreen shows live state (not the offline warning)?", interactive)
        record(PASS if v else (SKIP if v is None else FAIL), "touchscreen is connected")

    # ── 5. paste (the untested path) ─────────────────────────────────────────
    print("\n[5] paste → keystrokes  (the path never exercised on hardware)")
    probe = "hidproxbox qa 123"
    print(f"      Put the cursor in a text editor on the ACTIVE computer.")
    if interactive:
        input("      Press Enter when ready… ")
    try:
        t0 = time.monotonic()
        _, res = c.api("/api/paste", "POST", {"text": probe}, timeout=120)
        elapsed = time.monotonic() - t0
        if "error" in res:
            record(FAIL, "POST /api/paste", f"{res['error']}")
        else:
            expected = len(probe)
            ok = res.get("sent") == expected and not res.get("dropped")
            record(PASS if ok else FAIL,
                   f"POST /api/paste reports {expected} chars sent",
                   f"got {res}")
            print(f"      took {elapsed:.1f}s for {expected} chars "
                  f"({elapsed/max(expected,1)*1000:.0f} ms/char)")
        if interactive:
            v = ask(f"Did exactly '{probe}' appear on the active computer?", interactive)
            record(PASS if v else (SKIP if v is None else FAIL),
                   "pasted text arrives verbatim")
            if v is False:
                print("      Record exactly what landed — wrong characters point at a\n"
                      "      CHAR_MAP/layout mismatch (CHAR_MAP is US ANSI only);\n"
                      "      nothing landing points at the CH552T serial link.")
    except (urllib.error.URLError, OSError) as exc:
        record(FAIL, "POST /api/paste", str(exc))

    # newline behaviour — '\n' maps to Enter (0x28), so it submits
    if interactive:
        print("\n      '\\n' maps to Enter (0x28): a trailing newline SUBMITS on the target.")
        v = ask("Test a trailing newline now?", interactive)
        if v:
            try:
                _, res = c.api("/api/paste", "POST", {"text": "qa-newline\n"}, timeout=60)
                v2 = ask("Did the line submit (Enter pressed) on the target?", interactive)
                record(PASS if v2 else (SKIP if v2 is None else FAIL),
                       "trailing newline submits on target", f"api said {res}")
            except (urllib.error.URLError, OSError) as exc:
                record(FAIL, "trailing newline submits on target", str(exc))

    # ── 6. responsiveness during a paste ─────────────────────────────────────
    print("\n[6] panel stays live during a long paste")
    try:
        import threading
        worst = [0.0]
        stop = threading.Event()

        def poll():
            while not stop.is_set():
                t0 = time.monotonic()
                try:
                    c.api("/api/status", timeout=5)
                    worst[0] = max(worst[0], time.monotonic() - t0)
                except Exception:
                    worst[0] = float("inf")
                time.sleep(0.1)

        t = threading.Thread(target=poll, daemon=True)
        t.start()
        c.api("/api/paste", "POST", {"text": "x" * 120}, timeout=120)
        stop.set()
        t.join(timeout=5)
        record(PASS if worst[0] < 0.5 else FAIL,
               "status poll stays under display.py's 0.5s timeout during a paste",
               f"worst {worst[0]*1000:.0f} ms")
    except (urllib.error.URLError, OSError) as exc:
        record(SKIP, "status poll during paste", str(exc))

    # ── summary ──────────────────────────────────────────────────────────────
    counts = {k: sum(1 for s, _, _ in results if s == k) for k in (PASS, FAIL, SKIP)}
    print(f"\n{'─' * 60}")
    print(f"  {counts[PASS]} passed   {counts[FAIL]} failed   {counts[SKIP]} skipped\n")
    if counts[FAIL]:
        print("  Failures:")
        for s, name, detail in results:
            if s == FAIL:
                print(f"    • {name}" + (f" — {detail}" if detail else ""))
        print()
    return 1 if counts[FAIL] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
