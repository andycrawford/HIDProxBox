"""
router.py — Central routing / state machine

Maintains the three key state variables:
  active_computer  (1–4)   which computer receives HID output
  input_mode       usb|bt  which keyboard is the active input source
  output_mode      usb|bt  how reports reach the active computer

All input sources (USB keyboard, BT keyboard, GPIO macros) push
(source, ReportType, bytes) tuples to Router.report_queue.

The Router's dispatch thread filters by input_mode and forwards to
either the USB sink (HIDWriter) or the BT sink (BTOutput).

State change callbacks let gpio_watcher.py update LEDs instantly.
"""

import enum
import logging
import queue
import threading
from typing import Callable, Optional

import config

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────

class InputMode(str, enum.Enum):
    USB       = "usb"
    BLUETOOTH = "bluetooth"


class OutputMode(str, enum.Enum):
    USB       = "usb"
    BLUETOOTH = "bluetooth"


# Source labels used by input threads when pushing to report_queue
SOURCE_USB = "usb"
SOURCE_BT  = "bluetooth"
SOURCE_GPIO = "gpio"    # GPIO macros always pass through regardless of input_mode


# ─────────────────────────────────────────────────────────────────────────────

class Router(threading.Thread):
    """
    Drains report_queue and routes reports to the correct output sink
    based on the current state (active_computer, input_mode, output_mode).

    Sinks are set after construction:
      router.set_usb_sink(callable(computer_id, report_type, data))
      router.set_bt_sink(callable(report_type, data))
    """

    def __init__(self) -> None:
        super().__init__(name="router", daemon=True)
        self._lock  = threading.Lock()
        self._stop  = threading.Event()

        # ── mutable state (always access under _lock) ─────────────────────────
        self._active_computer : int        = 1
        self._input_mode      : InputMode  = InputMode.USB
        self._output_mode     : OutputMode = OutputMode.USB

        # ── shared queue all input sources push into ──────────────────────────
        self.report_queue: queue.Queue = queue.Queue(maxsize=config.REPORT_QUEUE_SIZE)

        # ── output sinks (set from daemon.py after construction) ──────────────
        self._usb_sink: Optional[Callable] = None   # (computer_id, rtype, data)
        self._bt_sink : Optional[Callable] = None   # (rtype, data)

        # ── state-change callback (used by GPIOWatcher to update LEDs) ────────
        self._on_state_change: Optional[Callable] = None

        # ── serialises type_text() against concurrent web-UI pastes ───────────
        self._type_lock = threading.Lock()

        # ── ZSA layer-macro injection (runs off the caller's thread) ──────────
        # Sending a macro sleeps MACRO_KEY_HOLD_S + MACRO_KEY_GAP_S per step,
        # so it must never run inline in select_computer(): that would hold up
        # the stuck-key release on the computer being switched away from, and
        # stall whichever thread pressed the button (GPIO or a web handler).
        self._macro_queue  : queue.Queue = queue.Queue()
        self._macro_lock   = threading.Lock()
        self._macro_idle   = threading.Event()
        self._macro_idle.set()
        self._macro_thread : Optional[threading.Thread] = None
        # Bumped on every accepted computer switch; a queued macro whose
        # generation is stale belongs to a switch the operator already left.
        self._switch_gen = 0

    # ── sink wiring ───────────────────────────────────────────────────────────

    def set_usb_sink(self, sink: Callable) -> None:
        """sink(computer_id: int, report_type: ReportType, data: bytes)"""
        self._usb_sink = sink

    def set_bt_sink(self, sink: Callable) -> None:
        """sink(report_type: ReportType, data: bytes)"""
        self._bt_sink = sink

    def set_on_state_change(self, cb: Callable) -> None:
        """cb(active_computer, input_mode, output_mode) — called on any state change."""
        self._on_state_change = cb

    # ── state accessors ───────────────────────────────────────────────────────

    @property
    def active_computer(self) -> int:
        with self._lock:
            return self._active_computer

    @property
    def input_mode(self) -> InputMode:
        with self._lock:
            return self._input_mode

    @property
    def output_mode(self) -> OutputMode:
        with self._lock:
            return self._output_mode

    # ── state mutators ────────────────────────────────────────────────────────

    def select_computer(self, n: int) -> None:
        """Switch active output target to computer n (1–4).

        Order matters. The old computer's keys are released *first* and
        synchronously: a key the operator is physically holding across the
        switch has to come up on the machine being left, and nothing may be
        allowed to delay that. The ZSA layer macro for the new computer is
        then handed to a background worker, because sending it sleeps
        MACRO_KEY_HOLD_S + MACRO_KEY_GAP_S per step (~420 ms for a six-step
        macro) and this method runs on the GPIO watcher or a web request
        handler.
        """
        if n not in config.COMPUTERS:
            log.warning("select_computer: invalid computer id %d", n)
            return
        with self._lock:
            if self._active_computer == n:
                return
            old = self._active_computer
            self._active_computer = n
            out_mode = self._output_mode
            self._switch_gen += 1
            gen = self._switch_gen
        log.info("Active computer: %d → %d", old, n)
        # Release any held keys on the old computer to prevent stuck keys
        # (DVI-11/12/14/15). Two non-blocking sink calls — keep them first.
        self._release_old_computer(old, out_mode)
        # Then queue the ZSA layer-switch macro for the NEW computer so the
        # keyboard lands on the matching Oryx layer.
        self._queue_zsa_layer_macro(n, out_mode, gen)
        self._notify()

    # ── ZSA layer macro ───────────────────────────────────────────────────────

    def _zsa_macro_steps(self, computer: int) -> Optional[list]:
        """Resolve the configured ZSA layer macro for *computer* to its steps."""
        macro_name = config.ZSA_LAYER_MACROS.get(computer, "")
        if not macro_name:
            return None
        steps = config.MACROS.get(macro_name)
        if not steps:
            log.warning("ZSA layer macro %r for computer %d not found in MACROS",
                        macro_name, computer)
            return None
        return steps

    def _queue_zsa_layer_macro(self, computer: int, out_mode, gen: int) -> None:
        """Hand the ZSA layer macro for *computer* to the macro worker.

        No-op when the slot has no macro configured (the shipped default), so
        a switch costs nothing extra and no worker thread is ever started.
        """
        if self._zsa_macro_steps(computer) is None:
            return
        with self._macro_lock:
            self._macro_idle.clear()
            self._macro_queue.put((gen, computer, out_mode))
            if self._macro_thread is None or not self._macro_thread.is_alive():
                self._macro_thread = threading.Thread(
                    target=self._macro_worker, name="router-macro", daemon=True)
                self._macro_thread.start()

    def _macro_worker(self) -> None:
        """Drain queued ZSA layer macros, newest switch wins."""
        while not self._stop.is_set():
            try:
                gen, computer, out_mode = self._macro_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                with self._lock:
                    stale = gen != self._switch_gen or out_mode != self._output_mode
                if stale:
                    # The operator has already switched again (or flipped the
                    # output path) — this macro would land on the wrong layer.
                    log.debug("ZSA layer macro for computer %d superseded", computer)
                    continue
                # Serialised against type_text(): both bypass report_queue and
                # write straight to the sink, so without this they interleave
                # keystrokes.
                with self._type_lock:
                    self._send_zsa_layer_macro(computer, out_mode)
            except Exception as exc:
                log.warning("ZSA layer macro worker error: %s", exc)
            finally:
                self._macro_queue.task_done()
                with self._macro_lock:
                    if self._macro_queue.empty():
                        self._macro_idle.set()

    def _send_zsa_layer_macro(self, computer: int, out_mode) -> None:
        """Send the ZSA layer-switch macro for slot *computer* to the sink.

        Blocking — only ever call this from the macro worker. Reports go
        straight to the sink, bypassing report_queue, so the macro is not
        filtered by input_mode.
        """
        import time as _time
        from hid_writer import ReportType, NULL_KEYBOARD

        steps = self._zsa_macro_steps(computer)
        if steps is None:
            return

        log.debug("ZSA layer macro → computer %d (%d step(s))", computer, len(steps))
        for step in steps:
            try:
                if out_mode == OutputMode.USB:
                    if self._usb_sink:
                        self._usb_sink(computer, ReportType.KEYBOARD, step)
                        _time.sleep(config.MACRO_KEY_HOLD_S)
                        self._usb_sink(computer, ReportType.KEYBOARD, NULL_KEYBOARD)
                        _time.sleep(config.MACRO_KEY_GAP_S)
                else:
                    if self._bt_sink:
                        self._bt_sink(ReportType.KEYBOARD, step)
                        _time.sleep(config.MACRO_KEY_HOLD_S)
                        self._bt_sink(ReportType.KEYBOARD, NULL_KEYBOARD)
                        _time.sleep(config.MACRO_KEY_GAP_S)
            except Exception as exc:
                log.warning("_send_zsa_layer_macro: send error: %s", exc)
                return

    def wait_for_macros(self, timeout: float = 5.0) -> bool:
        """Block until no ZSA layer macro is queued or in flight.

        Returns False on timeout. For tests — normal operation never waits on
        the macro worker, which is the whole point of it.
        """
        return self._macro_idle.wait(timeout)

    def _release_old_computer(self, old_computer: int, out_mode) -> None:
        """Send null HID reports to old_computer so no keys remain held."""
        from hid_writer import NULL_KEYBOARD, NULL_MOUSE, ReportType
        if out_mode == OutputMode.USB:
            if self._usb_sink:
                try:
                    self._usb_sink(old_computer, ReportType.KEYBOARD, NULL_KEYBOARD)
                    self._usb_sink(old_computer, ReportType.MOUSE, NULL_MOUSE)
                except Exception as exc:
                    log.warning("select_computer: failed to send null reports to computer %d: %s", old_computer, exc)
        else:
            # BT output — send null keyboard report to clear any held keys
            if self._bt_sink:
                try:
                    self._bt_sink(ReportType.KEYBOARD, NULL_KEYBOARD)
                except Exception as exc:
                    log.warning("select_computer: failed to send BT null report: %s", exc)

    def set_input_mode(self, mode: InputMode) -> None:
        """Switch active keyboard input source."""
        with self._lock:
            if self._input_mode == mode:
                return
            self._input_mode = mode
        log.info("Input mode: %s", mode.value)
        self._notify()

    def toggle_input(self) -> None:
        with self._lock:
            new = InputMode.BLUETOOTH if self._input_mode == InputMode.USB else InputMode.USB
            self._input_mode = new
        log.info("Input mode toggled → %s", new.value)
        self._notify()

    def set_output_mode(self, mode: OutputMode) -> None:
        """Switch output delivery method for the active computer."""
        with self._lock:
            if self._output_mode == mode:
                return
            self._output_mode = mode
        log.info("Output mode: %s", mode.value)
        self._notify()

    def toggle_output(self) -> None:
        with self._lock:
            new = OutputMode.BLUETOOTH if self._output_mode == OutputMode.USB else OutputMode.USB
            self._output_mode = new
        log.info("Output mode toggled → %s", new.value)
        self._notify()

    def snapshot(self) -> tuple:
        """Return (active_computer, input_mode, output_mode) atomically."""
        with self._lock:
            return (self._active_computer, self._input_mode, self._output_mode)

    # ── text injection ────────────────────────────────────────────────────────

    def type_text(self, text: str) -> dict:
        """Type *text* on the active computer as a sequence of HID keystrokes.

        Returns {"sent": n, "skipped": n} — characters outside CHAR_MAP (the US
        ANSI layout) are skipped rather than failing the whole request.
        Returns {"error": str} if no output sink is wired for the current mode,
        or if the sink accepted nothing (e.g. the CH552T serial link is down or
        no Bluetooth host is connected). Only keystrokes the sink confirms are
        counted in "sent", so the UI cannot report success for a paste that
        never reached the target computer.

        Reports are sent straight to the sink, bypassing report_queue, so the
        keystrokes are not filtered by input_mode (this is not a keyboard
        source — it is a direct injection on behalf of the web UI).

        Serialised on _type_lock: the web server is threaded, so two pastes
        arriving together would otherwise interleave their keystrokes.
        """
        import time as _time
        from hid_writer import ReportType, NULL_KEYBOARD
        from web_ui import CHAR_MAP

        with self._lock:
            computer = self._active_computer
            out_mode = self._output_mode

        if out_mode == OutputMode.USB and not self._usb_sink:
            return {"error": "no USB output sink wired"}
        if out_mode == OutputMode.BLUETOOTH and not self._bt_sink:
            return {"error": "no Bluetooth output sink wired"}

        with self._type_lock:
            sent = skipped = dropped = 0
            for ch in text:
                entry = CHAR_MAP.get(ch)
                if entry is None:
                    skipped += 1
                    continue
                keycode, modifier = entry
                report = bytes([modifier, 0x00, keycode, 0x00, 0x00, 0x00, 0x00, 0x00])
                try:
                    if out_mode == OutputMode.USB:
                        ok = self._usb_sink(computer, ReportType.KEYBOARD, report)
                        _time.sleep(config.MACRO_KEY_HOLD_S)
                        self._usb_sink(computer, ReportType.KEYBOARD, NULL_KEYBOARD)
                    else:
                        ok = self._bt_sink(ReportType.KEYBOARD, report)
                        _time.sleep(config.MACRO_KEY_HOLD_S)
                        self._bt_sink(ReportType.KEYBOARD, NULL_KEYBOARD)
                    _time.sleep(config.MACRO_KEY_GAP_S)
                except Exception as exc:
                    log.warning("type_text: send error after %d chars: %s", sent, exc)
                    return {"sent": sent, "skipped": skipped, "error": str(exc)}
                # A sink predating the bool contract returns None; treat that as
                # delivered rather than silently reporting every paste as failed.
                if ok is False:
                    dropped += 1
                else:
                    sent += 1

        if dropped and not sent:
            link = "CH552T serial link" if out_mode == OutputMode.USB else "Bluetooth connection"
            log.error("type_text: all %d keystroke(s) dropped → computer %d", dropped, computer)
            return {"sent": 0, "skipped": skipped,
                    "error": f"nothing was typed — {link} to computer {computer} is down"}

        log.info("type_text: sent %d chars (%d skipped, %d dropped) → computer %d",
                 sent, skipped, dropped, computer)
        result = {"sent": sent, "skipped": skipped}
        if dropped:
            result["dropped"] = dropped
        return result

    # ── dispatch loop ─────────────────────────────────────────────────────────

    def run(self) -> None:
        log.info("Router dispatch loop started.")
        while not self._stop.is_set():
            try:
                source, report_type, data = self.report_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            try:
                self._dispatch(source, report_type, data)
            except Exception as exc:
                log.error("Router dispatch error: %s", exc)
            finally:
                self.report_queue.task_done()

    def stop(self) -> None:
        self._stop.set()
        self.join(timeout=3)
        # The macro worker is a daemon thread and only checks _stop between
        # macros, so give an in-flight one a moment rather than hanging on it.
        worker = self._macro_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=1)

    # ── internal dispatch ─────────────────────────────────────────────────────

    def _dispatch(self, source: str, report_type, data: bytes) -> None:
        with self._lock:
            computer  = self._active_computer
            inp_mode  = self._input_mode
            out_mode  = self._output_mode

        # GPIO macros bypass the input_mode filter (always pass through)
        if source == SOURCE_BT  and inp_mode != InputMode.BLUETOOTH:
            return
        if source == SOURCE_USB and inp_mode != InputMode.USB:
            return

        if out_mode == OutputMode.USB:
            if self._usb_sink:
                self._usb_sink(computer, report_type, data)
        else:
            if self._bt_sink:
                self._bt_sink(report_type, data)

    # ── notification ──────────────────────────────────────────────────────────

    def _notify(self) -> None:
        if self._on_state_change:
            try:
                self._on_state_change(*self.snapshot())
            except Exception as exc:
                log.warning("State-change callback error: %s", exc)
