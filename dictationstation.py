"""Dictation anywhere in Windows: double-tap right Alt, speak, double-tap again.

The text is built live in a small overlay and pasted where the cursor is. Spoken
commands such as "cut that" or "add a comma here" are applied, not typed.
Esc throws the dictation away. Close the DictationStation window to quit.
"""
import collections
import ctypes
import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from ctypes import wintypes
from tkinter import ttk

APP_DIR = os.path.dirname(os.path.abspath(__file__))
APP_ID = "MrMikojo.DictationStation"     # the same as in installer.iss
if sys.stdout is None or sys.stderr is None:        # started with pythonw: no console
    _dir = os.path.join(os.path.expanduser("~"), ".dictationstation")
    os.makedirs(_dir, exist_ok=True)
    _log_path = os.path.join(_dir, "app.log")
    try:
        if os.path.exists(_log_path) and os.path.getsize(_log_path) > 1_000_000:
            os.replace(_log_path, _log_path + ".old")
    except OSError:
        pass
    _log = open(_log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

import numpy as np
import sounddevice as sd
import win32clipboard
import win32con

import voice
from focus import text_box_selected
from providers import (PROVIDERS, SAMPLE_RATE, Client, DictationError, Pool, clean_segment, delete_key,
                       load_key, opencode_key, save_key, saved_key)

BLOCK = SAMPLE_RATE * 30 // 1000        # 30 ms of audio
SEGMENT_PAUSE_S = 0.4                   # a natural breath sends what was said so far, if that is
SEGMENT_MIN_S = 3.5                     # at least this much: keeps 130+ WPM speech streaming live
LONG_PAUSE_S = 0.9                      # after this pause, shorter pieces are sent too
SOFT_SEGMENT_S = 8.5                    # after this much continuous speech, split on any tiny breath
MICRO_PAUSE_S = 0.15                    # a brief dip between words to avoid chopping mid-word
MAX_SEGMENT_S = 15                      # hard cap in normal mode (saving mode uses 25s)
SAVING_MAX_SEGMENT_S = 25
MIN_SPEECH_S = 0.15
LOCAL_WHISPER = "base.en"               # offline backup, if openai-whisper is installed
CLICK_WAIT_S = 30                       # how long to wait for a click if no text box was selected
LIVE_EDIT_GAP_S = 3.0                   # at most one live clean-up per this long (rate limits)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
winmm = ctypes.WinDLL("winmm")


# ------------------------------------------------------------------ keyboard
VK_ESCAPE, VK_LCONTROL, VK_RMENU, VK_MASK = 0x1B, 0xA2, 0xA5, 0xE8     # 0xE8 is an unassigned key
WM_KEYUP, WM_SYSKEYUP, WM_QUIT = 0x0101, 0x0105, 0x0012
INPUT_KEYBOARD, KEYEVENTF_KEYUP = 1, 0x0002


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("_pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080


def _send_keys(events: tuple[tuple[int, int], ...]):
    """Send a sequence of (vk, flags) key events atomically via SendInput."""
    arr = (INPUT * len(events))()
    for i, (vk, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
    user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


class DoubleTap:
    """Spots two quick, clean taps of one key. Times are in seconds."""
    MAX_HOLD = 0.35
    MAX_GAP = 0.45

    def __init__(self):
        self.down_at = None
        self.last_tap = None

    def key(self, is_target: bool, is_up: bool, now: float) -> bool:
        if not is_target:
            self.down_at = self.last_tap = None     # Alt+something is not a tap
            return False
        if not is_up:
            if self.down_at is None:                # ignore auto-repeat
                self.down_at = now
            return False
        held, self.down_at = (now - self.down_at if self.down_at is not None else None), None
        if held is None or held > self.MAX_HOLD:
            self.last_tap = None
            return False
        if self.last_tap is not None and now - self.last_tap <= self.MAX_GAP + held:
            self.last_tap = None
            return True
        self.last_tap = now
        return False


class Hotkeys(threading.Thread):
    """Watches for the double tap and, while dictating, Esc. No other key is looked at or kept."""

    def __init__(self, on_toggle, on_escape, escape_active):
        super().__init__(daemon=True)
        self.on_toggle, self.on_escape, self.escape_active = on_toggle, on_escape, escape_active
        self.ready = threading.Event()
        self.ok = False
        self._hook = None
        self._thread_id = None
        self._tap = DoubleTap()
        self._esc_down = False

    def run(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        self._proc = HOOKPROC(self._on_key)         # keep a reference: Windows calls it later
        self._hook = user32.SetWindowsHookExW(13, self._proc, kernel32.GetModuleHandleW(None), 0)
        self.ok = bool(self._hook)
        self.ready.set()
        msg = wintypes.MSG()
        try:
            while self.ok and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            if self._hook:
                user32.UnhookWindowsHookEx(self._hook)
                self._hook = None

    def stop(self):
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)

    def _on_key(self, code, wparam, lparam):
        if code == 0:
            info = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT))[0]
            vk = info.vkCode
            up = wparam in (WM_KEYUP, WM_SYSKEYUP)
            if vk == VK_ESCAPE and (self._esc_down or self.escape_active()):
                if not up and not self._esc_down:
                    self.on_escape()
                self._esc_down = not up
                return 1                            # the app underneath doesn't see this Esc
            # AltGr layouts emit a synthetic LControl (scanCode 0x21D) right before RAlt; ignore it.
            if vk != VK_MASK and not (vk == VK_LCONTROL and info.scanCode == 0x21D):
                if vk == VK_RMENU and not up and self._tap.down_at is None:
                    # A lone Alt tap opens the menu bar in many apps; a dummy key prevents that.
                    _send_keys(((VK_MASK, 0), (VK_MASK, KEYEVENTF_KEYUP)))
                if self._tap.key(vk == VK_RMENU, up, time.monotonic()):
                    self.on_toggle()
        return user32.CallNextHookEx(self._hook, code, wparam, lparam)


# ------------------------------------------------------------------ clipboard
def _open_clipboard():
    for _ in range(20):                             # another program may be holding it
        try:
            win32clipboard.OpenClipboard()
            return
        except win32clipboard.error:
            time.sleep(0.02)
    raise DictationError("Another program is blocking the clipboard.")


def read_clipboard() -> str | None:
    _open_clipboard()
    try:
        if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        return None
    finally:
        win32clipboard.CloseClipboard()


_CF_EXCLUDE_MONITOR = win32clipboard.RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing")
_CF_NO_HISTORY = win32clipboard.RegisterClipboardFormat("CanIncludeInClipboardHistory")


def write_clipboard(text: str, private: bool = False):
    _open_clipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        if private:                                 # keep it out of Win+V history
            win32clipboard.SetClipboardData(_CF_EXCLUDE_MONITOR, b"\x00\x00\x00\x00")
            win32clipboard.SetClipboardData(_CF_NO_HISTORY, b"\x00\x00\x00\x00")
    finally:
        win32clipboard.CloseClipboard()


def clear_clipboard():
    _open_clipboard()
    try:
        win32clipboard.EmptyClipboard()
    finally:
        win32clipboard.CloseClipboard()


class Paster:
    """Puts text into the focused app through the clipboard, and wipes it from there afterwards.

    The user's own copied text is put back. A dictation never is, so an old one can't be pasted again.
    """
    HOLD_S = 3.0                                    # busy apps read the clipboard late

    def __init__(self):
        self._lock = threading.RLock()
        self._mine = None                           # the dictation that is on the clipboard now
        self._users = None                          # the text the user had copied before it
        self._timer = None

    def _put(self, text, private):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        now = read_clipboard()
        if self._mine is None or now != self._mine:         # otherwise it's still the last dictation
            self._users = now
        self._mine = text
        write_clipboard(text, private)

    def paste(self, text: str):
        with self._lock:
            self._put(text, private=True)
            deadline = time.monotonic() + 2         # a held modifier would change Ctrl+V
            while time.monotonic() < deadline and any(
                    user32.GetAsyncKeyState(k) & 0x8000 for k in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
                time.sleep(0.02)
            _send_keys(((0x11, 0), (0x56, 0)))
            time.sleep(0.02)
            _send_keys(((0x56, KEYEVENTF_KEYUP), (0x11, KEYEVENTF_KEYUP)))
            self._timer = threading.Timer(self.HOLD_S, self.wipe)
            self._timer.daemon = True
            self._timer.start()

    def leave(self, text: str):
        """Leave the text on the clipboard for the user to paste. The next dictation wipes it."""
        with self._lock:
            self._put(text, private=False)
            self._users = None

    def wipe(self):
        """Take the pasted text off the clipboard, unless the user has copied something since."""
        with self._lock:
            if self._timer is None:
                return
            self._timer.cancel()
            self._timer = None
            try:
                if read_clipboard() == self._mine:
                    if self._users is None:
                        clear_clipboard()
                    else:
                        write_clipboard(self._users, private=True)
            except (DictationError, win32clipboard.error) as e:
                print("clearing the clipboard failed:", e)
            self._mine = self._users = None


paster = Paster()
paste = paster.paste


# ------------------------------------------------------------------ dictation
_local_model = None


def transcribe_offline(audio: np.ndarray) -> str:
    """Slower local Whisper, used only when no provider can transcribe, so speech isn't lost."""
    global _local_model
    import whisper
    if _local_model is None:
        _local_model = whisper.load_model(LOCAL_WHISPER)
    return clean_segment(_local_model.transcribe(audio, language="en", fp16=False)["text"])


# ------------------------------------------------------------------ microphone
class WAVEINCAPSW(ctypes.Structure):
    _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD), ("vDriverVersion", wintypes.UINT),
                ("szPname", wintypes.WCHAR * 32), ("dwFormats", wintypes.DWORD),
                ("wChannels", wintypes.WORD), ("wReserved1", wintypes.WORD)]


winmm.waveInGetNumDevs.argtypes = []
winmm.waveInGetNumDevs.restype = wintypes.UINT
winmm.waveInGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(WAVEINCAPSW), wintypes.UINT]
winmm.waveInGetDevCapsW.restype = wintypes.UINT

_last_audio_sig: tuple | None = None


def audio_topology_signature() -> tuple:
    """Fast (<1 ms) snapshot of Windows recording devices, with index 0 as the current Windows default."""
    try:
        count = winmm.waveInGetNumDevs()
        names = []
        caps = WAVEINCAPSW()
        size = ctypes.sizeof(caps)
        for i in range(count):
            if winmm.waveInGetDevCapsW(i, ctypes.byref(caps), size) == 0:
                names.append(caps.szPname)
        return (count, tuple(names))
    except Exception:  # noqa: BLE001
        return ()


def find_mics(refresh: bool) -> tuple[dict, str]:
    """({name: device index}, name of the Windows default). Refresh only while no mic is open."""
    global _last_audio_sig
    if refresh:
        sd._terminate()                 # otherwise mics plugged in after the start are never seen
        sd._initialize()
    _last_audio_sig = audio_topology_signature()
    for api in sd.query_hostapis():
        if "WASAPI" in api["name"]:
            devices = {i: sd.query_devices(i) for i in api["devices"]}
            mics = {d["name"]: i for i, d in devices.items() if d["max_input_channels"]}
            default = devices.get(api["default_input_device"])
            return mics, default["name"] if default else ""
    return {}, ""


def open_mic(name: str, on_block):
    """Start the named mic, or the Windows default if it's gone. Returns (stream, its name).

    Avoids tearing down PortAudio on every dictation; refreshes automatically when Windows'
    recording devices or default mic changed (e.g. a headset was plugged in), or if opening fails.
    """
    sig = audio_topology_signature()
    changed = _last_audio_sig is not None and sig != _last_audio_sig
    attempts = (True,) if changed else (False, True)
    last_err = None
    for refresh in attempts:
        mics, default = find_mics(refresh=refresh)
        if name and name not in mics and not refresh:
            continue
        chosen = name if name in mics else default
        options = {}
        if chosen:
            options = {"device": mics[chosen], "extra_settings": sd.WasapiSettings(auto_convert=True)}
        try:
            stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=BLOCK,
                                    callback=lambda data, *_: on_block(data[:, 0].copy()), **options)
            try:
                stream.start()
            except Exception:
                stream.close()
                raise
            return stream, chosen or "your microphone"
        except Exception as e:  # noqa: BLE001
            last_err = e
            if refresh:
                raise
    raise last_err


def volume(block: np.ndarray) -> float:
    return float(np.sqrt(np.mean(block ** 2)))


MISSED_MARKER = "[missed speech]"


class Session:
    """One dictation. feed() takes audio; finish() returns (text, cleaned_up)."""

    def __init__(self, pool, settings, on_text=lambda text, pending: None):
        self.pool, self.settings, self.on_text = pool, settings, on_text
        self.cancelled = False
        self._lock = threading.Lock()
        self.lines: list[str] = []
        self.missed: dict = {}                  # line number -> audio no provider could transcribe
        self.problem = ""
        self.saving = pool.speech_low()         # few requests left: only send long pieces
        self.edited, self.edited_lines = "", 0
        self._edited_with_best = False
        self._block_q: queue.Queue = queue.Queue()
        self._segments: queue.Queue = queue.Queue()
        self._changed = threading.Event()
        self._stop_event = threading.Event()
        self._finishing = False
        self._done = False
        self._workers = [threading.Thread(target=t, daemon=True)
                         for t in (self._split_loop, self._speech_loop, self._edit_loop)]
        for t in self._workers:
            t.start()

    def feed(self, block: np.ndarray):
        self._block_q.put(block)

    def cancel(self):
        self.cancelled = True
        self._finishing = True
        self._stop_event.set()
        self._block_q.put(None)
        self._changed.set()

    def finish(self) -> tuple[str, bool]:
        # Prevent _edit_loop from starting a wasted live edit on the final chunk.
        self._finishing = True
        self._stop_event.set()
        self._block_q.put(None)
        self._workers[0].join()
        self._workers[1].join()
        self._done = True
        self._changed.set()
        self._workers[2].join()
        for i, audio in list(self.missed.items()):      # it may have been a hiccup
            if self.cancelled:
                break
            try:
                ctx = " ".join(x for x in self.lines[:i] if x and x != MISSED_MARKER)
                self.lines[i] = self.pool.transcribe(audio, ctx)
                del self.missed[i]
            except DictationError as e:
                self.problem = str(e)
        self.lines = [x for x in self.lines if x]
        valid = [x for x in self.lines if x != MISSED_MARKER]
        if self.cancelled or not valid:
            return "", True
        if not self.pool.has_edit_provider():
            return voice.expand(self.pool.replacements, " ".join(valid)), True
        # Skip a redundant final LLM call if the live edit already processed all lines with the best model.
        if not self.missed and self.edited_lines == len(self.lines) and self._edited_with_best:
            return self.edited, True
        try:
            self._edit()                    # the live text came from a smaller model
        except DictationError as e:
            print("final clean-up failed:", e)
            if self.edited_lines < len(self.lines):
                return " ".join(valid), False
        return self.edited, True

    def _split_loop(self):
        """Cut the audio into segments at pauses."""
        block_s = BLOCK / SAMPLE_RATE
        min_level = max(float(self.settings["min_level"]), 1e-5)
        ratio = max(float(self.settings["noise_ratio"]), 1.2)
        noise = min_level / ratio
        buf, speech_s, quiet_s = [], 0.0, 0.0
        while (block := self._block_q.get()) is not None:
            level = volume(block)
            threshold = max(min_level, min(noise * ratio, min_level * 2.0))
            loud = level > threshold
            if not loud and (level < min_level or quiet_s >= 0.3):
                # Adapt quickly downward when the room quiets, slowly upward to avoid runaway drift.
                alpha = 0.02 if level > noise else 0.10
                noise = min(min_level, (1.0 - alpha) * noise + alpha * level)
            buf.append(block)
            speech_s += block_s * loud
            quiet_s = 0.0 if loud else quiet_s + block_s
            if speech_s == 0:
                buf = buf[-12:]                     # keep a little lead-in before the first word
            elif speech_s < MIN_SPEECH_S and quiet_s >= LONG_PAUSE_S:
                # Discard brief non-speech clicks/breaths instead of buffering 25s in saving mode.
                buf, speech_s, quiet_s = buf[-12:], 0.0, 0.0
            else:
                dur_s = len(buf) * block_s
                max_s = SAVING_MAX_SEGMENT_S if self.saving else MAX_SEGMENT_S
                should_send = dur_s >= max_s or (not self.saving and (
                    quiet_s >= LONG_PAUSE_S
                    or (quiet_s >= SEGMENT_PAUSE_S and dur_s >= SEGMENT_MIN_S)
                    or (quiet_s >= MICRO_PAUSE_S and dur_s >= SOFT_SEGMENT_S)))
                if should_send:
                    self._send(buf, speech_s, quiet_s)
                    buf, speech_s, quiet_s = [], 0.0, 0.0
        self._send(buf, speech_s, quiet_s)
        self._segments.put(None)

    def _send(self, buf, speech_s, quiet_s=0.0):
        if speech_s >= MIN_SPEECH_S and buf:
            # Trim excess trailing silence (keep ~0.3s) to reduce Whisper hallucinations and upload size.
            block_s = BLOCK / SAMPLE_RATE
            excess = int(max(0.0, quiet_s - 0.3) / block_s)
            trimmed = buf[:-excess] if 0 < excess < len(buf) else buf
            if trimmed:
                self._segments.put(np.concatenate(trimmed))

    def _speech_loop(self):
        while (audio := self._segments.get()) is not None:
            if self.cancelled:
                continue
            with self._lock:
                ctx = " ".join(x for x in self.lines if x != MISSED_MARKER)
            try:
                text = self.pool.transcribe(audio, ctx)
            except DictationError as e:
                print("speech failed, trying local Whisper:", e)
                try:
                    text = transcribe_offline(audio)
                except Exception as e2:  # noqa: BLE001
                    print("local Whisper failed:", e2)
                    text, self.problem = MISSED_MARKER, str(e)
                    with self._lock:
                        self.missed[len(self.lines)] = audio
            if text:
                with self._lock:
                    self.lines.append(text)
                self._show()
                self._changed.set()

    def _edit_loop(self):
        """Live clean-up. Always works from everything said, so later commands can fix early text."""
        last = 0.0
        while not self._done and not self._finishing and not self.cancelled:
            self._changed.wait()
            self._changed.clear()
            if self._done or self._finishing or self.cancelled:
                break
            with self._lock:
                line_count = len(self.lines)
            # Keep short dictations snappy (3s), ease off on long dictations (up to 8s) or saving mode.
            base_gap = 6.0 if self.saving else LIVE_EDIT_GAP_S
            gap = min(8.0, max(base_gap, line_count * 0.6))
            remaining = gap - (time.monotonic() - last)
            if remaining > 0 and self._stop_event.wait(remaining):
                break
            with self._lock:
                unchanged = self.edited_lines == len(self.lines)
            if self._done or self._finishing or self.cancelled or unchanged or not self.pool.has_edit_provider():
                continue
            last = time.monotonic()
            try:
                self._edit(live=True)
            except DictationError as e:
                print("live clean-up skipped:", e)      # finish() tries again

    def _edit(self, live=False):
        with self._lock:
            n = len(self.lines)
            snapshot = list(self.lines[:n])
            prev_edited = self.edited
        valid = [x for x in snapshot if x != MISSED_MARKER]
        if not valid:
            return
        raw = "\n".join(valid)
        used_best = (not live) or self.pool.live_is_best()
        text = self.pool.edit(raw, live)
        if live and not used_best and voice.lost_much(prev_edited, text):
            # the small model may be wrong; ask the best one
            text = self.pool.edit(raw)
            used_best = True
        with self._lock:
            self.edited = text
            self.edited_lines = n
            self._edited_with_best = used_best
        self._show()

    def _show(self):
        if not self.cancelled:
            with self._lock:
                edited = self.edited
                pending = " ".join(self.lines[self.edited_lines:])
            self.on_text(edited, pending)


# ------------------------------------------------------------------ windows
BG, TEXT, DIM, ACCENT, RED = "#1f1e1d", "#f2efe9", "#9b968e", "#d97757", "#e07070"
GREEN, AMBER, GREY = "#4fa873", "#b07d2b", "#5a5651"
FIELD = "#2f2d2b"
SHADE = "#7d4a39"                       # a darker ACCENT, for the wave at the back


def button(parent, text, command, color="#3a3836"):
    return tk.Button(parent, text=text, command=command, bg=color, fg=TEXT, activebackground=color,
                     activeforeground=TEXT, relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
                     font=("Segoe UI", 9))


class VoiceLine(tk.Canvas):
    """Two woven waves, flat when quiet. Together they make a lips shape: full in the middle, closed at the corners."""
    WAVES = 5                               # waves across the whole line

    def __init__(self, parent, width, height=56):
        super().__init__(parent, width=width, height=height, bg=BG, highlightthickness=0)
        self.H = height
        self.x = np.linspace(-1, 1, 161)
        lips = np.clip(1 - (self.x / 0.8) ** 2, 0, None) ** 1.5
        self.upper = 0.375 * height * lips * (1 - 0.35 * np.exp(-(self.x / 0.1) ** 2))      # with the dip of an upper lip
        self.lower = 0.41 * height * lips
        self.xs = (self.x + 1) / 2 * width
        # (line, colour while speaking, how far it is shifted); the front wave is drawn last
        self.lines = [(self.create_line(0, 0, 1, 0, width=2, smooth=True), color, shift)
                      for color, shift in ((SHADE, 0.5), (ACCENT, 0.0))]
        self.reset()

    def reset(self):
        self.swing = 0.0
        self.draw(0.0, 1.0)

    def draw(self, level, speech_level):
        loud = min(1.0, max(0.0, level / max(speech_level, 1e-6) - 0.6) / 8) ** 0.6
        self.swing += (loud - self.swing) * (0.3 if loud > self.swing else 0.1)         # quick up, slow down
        phase = 0.6 * time.monotonic()
        for line, color, shift in self.lines:
            wave = np.sin(2 * np.pi * (self.WAVES / 2 * self.x - phase - shift))
            ys = self.H / 2 - self.swing * wave * np.where(wave > 0, self.upper, self.lower)
            self.coords(line, *np.column_stack((self.xs, ys)).ravel().tolist())
            self.itemconfig(line, fill=color if self.swing > 0.1 else DIM)


class Overlay(tk.Toplevel):
    """Floating draft. Stays non-activating until clicked, so the user can either keep typing
    in their app or click into the popup to make quick edits before double-tapping right Alt.
    """
    W, H = 640, 198                         # room for four whole lines of text

    def __init__(self, master, on_user_edit=lambda: None):
        super().__init__(master, bg=BG)
        self.on_user_edit = on_user_edit
        self._editable = False
        self._programmatic = False
        self.edited_by_user = False
        self.manual_text = ""
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        top = tk.Frame(self, bg=BG)
        top.pack(fill=tk.X, padx=16, pady=(12, 4))
        self.dot = tk.Label(top, text="\u25cf", bg=BG, fg=ACCENT, font=("Segoe UI", 12))
        self.dot.pack(side=tk.LEFT)
        self.status = tk.Label(top, bg=BG, fg=TEXT, font=("Segoe UI", 10))
        self.status.pack(side=tk.LEFT, padx=6)
        self.hint = tk.Label(top, bg=BG, fg=DIM, font=("Segoe UI", 9))
        self.hint.pack(side=tk.RIGHT)
        self.body = tk.Text(self, bg=BG, fg=TEXT, insertbackground=TEXT, selectbackground=ACCENT,
                            selectforeground=TEXT, relief=tk.FLAT, wrap=tk.WORD, font=("Segoe UI", 12),
                            highlightthickness=0, padx=16, pady=2, state=tk.DISABLED, takefocus=1, undo=True)
        self.body.tag_configure("pending", foreground=DIM)
        self.body.bind("<Button-1>", self._on_click)
        self.body.bind("<<Modified>>", self._on_modified)
        self.scope = VoiceLine(self, self.W - 32)               # before there is text
        self.bar = VoiceLine(self, self.W - 32, 22)             # below the text
        self.wave = None                                        # the one in use while listening
        self.bar.pack(side=tk.BOTTOM, pady=(2, 8))
        self.body.pack(fill=tk.BOTH, expand=True)
        self.hide()
        self.update_idletasks()
        self.hwnd = user32.GetAncestor(self.winfo_id(), 2)
        self._set_noactivate(True)

    def _set_noactivate(self, on: bool):
        if not getattr(self, "hwnd", None):
            return
        style = user32.GetWindowLongW(self.hwnd, -20)
        if on:
            style = style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        else:
            style = (style & ~WS_EX_NOACTIVATE) | WS_EX_TOOLWINDOW
        user32.SetWindowLongW(self.hwnd, -20, style)

    def _on_click(self, _event=None):
        if not self._editable:
            return
        self._set_noactivate(False)
        user32.SetForegroundWindow(self.hwnd)
        self.body.focus_set()

    def _on_modified(self, _event=None):
        if not self.body.edit_modified():
            return
        self.body.edit_modified(False)
        if self._programmatic or not self._editable:
            return
        self.manual_text = self.body.get("1.0", "end-1c")
        self.body.tag_remove("pending", "1.0", tk.END)
        first_edit = not self.edited_by_user
        self.edited_by_user = True
        if first_edit:
            self.on_user_edit()

    def set_editable(self, on: bool):
        self._editable = on
        self.body.config(state=tk.NORMAL if on else tk.DISABLED, cursor="xterm" if on else "arrow")
        if not on:
            self.edited_by_user = False
            self.manual_text = ""
            self._set_noactivate(True)

    def get_text(self) -> str:
        return self.body.get("1.0", "end-1c")

    def show(self, top=False):
        x, y = (self.winfo_screenwidth() - self.W) // 2, 40 if top else self.winfo_screenheight() - self.H - 90
        self.geometry(f"{self.W}x{self.H}+{x}+{y}")

    def hide(self):
        self.geometry(f"{self.W}x{self.H}+-9000+-9000")     # moving it avoids focus changes
        self.edited_by_user = False
        self.manual_text = ""
        self._set_noactivate(True)

    def listen(self, on=True):
        """Show the big wave until there is text, then the slim one below it."""
        self.wave = self.scope if on else None
        self.scope.reset()
        self.bar.reset()
        self.bar.itemconfig("all", state=tk.HIDDEN)
        if on:
            self.scope.place(x=16, y=(self.H + 20 - self.scope.H) // 2)
        else:
            self.scope.place_forget()

    def set_status(self, text, color=ACCENT, hint="double-tap right Alt: insert   Esc: discard"):
        self.status.config(text=text)
        self.hint.config(text="" if color == RED else hint)
        self.dot.config(fg=color)

    def set_text(self, text, pending="", force=False):
        if self.edited_by_user and not force:
            return
        if self.wave is self.scope and (text or pending):
            self.scope.place_forget()
            self.bar.swing = self.scope.swing
            self.bar.itemconfig("all", state=tk.NORMAL)
            self.wave = self.bar
        self._programmatic = True
        try:
            self.body.config(state=tk.NORMAL)
            self.body.delete("1.0", tk.END)
            self.body.insert(tk.END, text)
            if pending:
                self.body.insert(tk.END, (" " if text else "") + pending, "pending")
            self.body.edit_modified(False)
            self.body.edit_reset()
            if not self._editable:
                self.body.config(state=tk.DISABLED)
            self.body.see(tk.END)
        finally:
            self._programmatic = False


def dark_dropdown(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=TEXT, arrowcolor=TEXT,
                    bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD, padding=6)
    style.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", TEXT)])
    style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])        # no arrows
    style.configure("Vertical.TScrollbar", troughcolor=BG, background=GREY, bordercolor=BG, lightcolor=GREY,
                    darkcolor=GREY, gripcount=0, width=8, arrowsize=8)
    style.map("Vertical.TScrollbar", background=[("active", DIM), ("disabled", BG)])
    for option, value in (("background", FIELD), ("foreground", TEXT), ("selectBackground", ACCENT)):
        root.option_add(f"*TCombobox*Listbox.{option}", value)


def field(parent, **kw):
    return tk.Entry(parent, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief=tk.FLAT,
                    font=("Segoe UI", 11), **kw)


def link(parent, text, command):
    label = tk.Label(parent, text=text, bg=BG, fg=ACCENT, cursor="hand2", font=("Segoe UI", 9))
    label.bind("<Button-1>", lambda e: command())
    return label


class KeySetup(tk.Toplevel):
    """Pick a provider, paste a key, Add. A key is tested before it is saved."""

    def __init__(self, app):
        super().__init__(app, bg=BG, padx=24, pady=18)
        self.app = app
        self.title("API Providers")
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.close)
        tk.Label(self, text="Add API Provider", bg=BG, fg=TEXT, font=("Segoe UI", 13)).pack(anchor="w")
        self.choice = ttk.Combobox(self, values=[p.label for p in PROVIDERS], state="readonly",
                                   font=("Segoe UI", 11))
        self.choice.current(0)
        self.choice.bind("<<ComboboxSelected>>", lambda e: self.pick())
        self.choice.pack(fill=tk.X, pady=(10, 8))
        line = tk.Frame(self, bg=BG)
        line.pack(fill=tk.X)
        self._testing = False
        self.entry = field(line, show="\u2022", width=36)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=5, padx=(0, 8))
        self.entry.bind("<Return>", lambda e: self.submit(self.entry.get()))
        self.add_btn = button(line, "Add", lambda: self.submit(self.entry.get()), ACCENT)
        self.add_btn.pack(side=tk.LEFT)
        links = tk.Frame(self, bg=BG)
        links.pack(fill=tk.X, pady=(6, 0))
        link(links, "Get a key", lambda: webbrowser.open(self.provider.key_page)).pack(side=tk.LEFT)
        self.opencode = link(links, "Use OpenCode's key", lambda: self.submit(self.found))
        self.note = tk.Label(self, bg=BG, fg=DIM, font=("Segoe UI", 9))
        self.note.pack(anchor="w", pady=(4, 0))
        tk.Frame(self, bg=FIELD, height=1).pack(fill=tk.X, pady=(8, 10))
        self.added = tk.Frame(self, bg=BG)
        self.added.pack(fill=tk.X)
        self.pick()
        self.refresh()
        self.entry.focus_set()

    @property
    def provider(self):
        return PROVIDERS[self.choice.current()]

    def pick(self):
        self.choice.selection_clear()
        self.entry.delete(0, tk.END)
        note = ("Speech only — also add Groq or Gemini for spoken edit commands."
                if not self.provider.edit_models else
                "Paste your key. One provider is enough; more are backups.")
        self.say(note, DIM)
        self.found = opencode_key(self.provider)
        self.opencode.pack_forget()
        if self.found:
            self.opencode.pack(side=tk.LEFT, padx=14)

    def refresh(self):
        for w in self.added.winfo_children():
            w.destroy()
        shown = [p for p in PROVIDERS if p.id in self.app.status]
        if not shown:
            tk.Label(self.added, text="Nothing added yet", bg=BG, fg=DIM, font=("Segoe UI", 10)).pack(anchor="w")
        for p in shown:
            color, note = self.app.status[p.id]
            row = tk.Frame(self.added, bg=BG)
            row.pack(fill=tk.X, pady=3)
            tk.Label(row, text="\u25cf", bg=BG, fg=color, font=("Segoe UI", 12)).pack(side=tk.LEFT)
            tk.Label(row, text=p.name, bg=BG, fg=TEXT, font=("Segoe UI", 11)).pack(side=tk.LEFT, padx=(4, 8))
            tk.Label(row, text=note, bg=BG, fg=RED if color == RED else DIM,
                     font=("Segoe UI", 9)).pack(side=tk.LEFT)
            if saved_key(p):
                button(row, "Remove", lambda p=p: self.remove(p)).pack(side=tk.RIGHT)
            else:
                tk.Label(row, text=f"from {p.env}", bg=BG, fg=DIM, font=("Segoe UI", 9)).pack(side=tk.RIGHT)

    def say(self, text, color=RED):
        self.note.config(text=text, fg=color)

    def submit(self, key):
        if self._testing:
            return
        p, key = self.provider, key.strip()
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            self.say("Paste the whole key first.")
            return
        self._testing = True
        self.add_btn.config(state=tk.DISABLED)
        self.say(f"Testing {p.name}\u2026", DIM)

        def work():
            client, error = Client(p, key), None
            try:
                client.check()
                save_key(p, key)
            except DictationError as e:
                error = str(e)
            except Exception as e:  # noqa: BLE001
                print("saving the key failed:", type(e).__name__)
                error = "Windows couldn't save the key."
            self.app.ui.put(lambda: self.done(client, error))
        threading.Thread(target=work, daemon=True).start()

    def done(self, client, error):
        if not error:
            self.app.connect(client, GREEN, "Connected")
        if self.winfo_exists():
            self._testing = False
            self.add_btn.config(state=tk.NORMAL)
            if error:
                self.say(error)
            else:
                self.entry.delete(0, tk.END)
                self.say(f"{client.provider.name} added.", DIM)

    def remove(self, p):
        delete_key(p)
        self.app.disconnect(p)

    def close(self):
        self.destroy()
        if self.app.pool.clients and not self.app.settings["voice_done"]:
            self.app.voice_setup()              # first time only


class WordLists(tk.Frame):
    """Tick People, Places or Phrases, type an entry, press +. Each one drops into a list with a minus."""
    MAX_H = 280                                         # scrolls beyond this

    def __init__(self, parent, app, changed, say):
        super().__init__(parent, bg=BG)
        tk.Frame(self, bg=BG, width=parent.WIDTH).pack()                  # keeps the window as wide as on other pages
        self.app, self.changed, self.say = app, changed, say
        self.view = tk.Canvas(self, bg=BG, highlightthickness=0, width=1, height=1)
        self.bar = ttk.Scrollbar(self, command=self.view.yview)
        self.view.config(yscrollcommand=self.bar.set)
        self.view.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.inner = tk.Frame(self.view, bg=BG)
        item = self.view.create_window(0, 0, window=self.inner, anchor="nw")
        self.view.bind("<Configure>", lambda e: self.view.itemconfig(item, width=e.width))
        self.inner.bind("<Configure>", lambda e: self.fit())
        self.ticks, self.boxes, self.panels, self.rows = {}, {}, {}, {}
        for group, words in voice.grouped(app.settings).items():
            part = tk.Frame(self.inner, bg=BG)
            part.pack(fill=tk.X)
            tick = self.ticks[group] = tk.BooleanVar(self, value=bool(words))
            tk.Checkbutton(part, text=group.capitalize(), variable=tick, command=lambda g=group: self.toggle(g),
                           bg=BG, fg=TEXT, selectcolor=FIELD, activebackground=BG, activeforeground=TEXT,
                           disabledforeground=DIM, highlightthickness=0, bd=0, cursor="hand2",
                           font=("Segoe UI", 11)).pack(anchor="w", pady=3)
            panel = self.panels[group] = tk.Frame(part, bg=BG)
            line = tk.Frame(panel, bg=BG)
            line.pack(fill=tk.X, padx=(22, 4))
            box = self.boxes[group] = field(line)
            box.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=5, padx=(0, 8))
            box.bind("<Return>", lambda e, g=group: self.add(g))
            button(line, "+", lambda g=group: self.add(g), ACCENT).pack(side=tk.LEFT)
            self.rows[group] = tk.Frame(panel, bg=BG)
            self.rows[group].pack(fill=tk.X, padx=(22, 4), pady=(4, 6))
            self.show(group)
            if words:
                panel.pack(fill=tk.X)
        self.wheel(self.inner)

    def fit(self):
        height = self.inner.winfo_reqheight()
        self.view.config(height=min(height, self.MAX_H), scrollregion=(0, 0, 0, height))
        if height > self.MAX_H:
            self.bar.pack(side=tk.RIGHT, fill=tk.Y)
        else:
            self.bar.pack_forget()

    def wheel(self, widget):
        for w in (widget, *widget.winfo_children()):
            if w is not widget:
                self.wheel(w)
            w.bind("<MouseWheel>", lambda e: self.view.yview_scroll(-e.delta // 60, "units")
                   if self.bar.winfo_manager() else None)

    def chosen(self):
        return [g for g, tick in self.ticks.items() if tick.get()]

    def toggle(self, group):
        if self.ticks[group].get():
            self.panels[group].pack(fill=tk.X)
            self.boxes[group].focus_set()
            self.reveal(group)
        else:
            self.panels[group].pack_forget()
        self.changed()

    def reveal(self, group):
        """Scroll so that the end of this list can be seen."""
        self.update_idletasks()
        self.fit()
        self.update_idletasks()
        part = self.panels[group].master
        self.view.yview_moveto((part.winfo_y() + part.winfo_reqheight() - self.MAX_H)
                               / max(1, self.inner.winfo_reqheight()))

    def show(self, group):
        rows = self.rows[group]
        for row in rows.winfo_children():
            row.destroy()
        for word in voice.grouped(self.app.settings)[group]:
            row = tk.Frame(rows, bg=BG)
            row.pack(fill=tk.X)
            tk.Label(row, text=f"\u2022  {word}", bg=BG, fg=TEXT, font=("Segoe UI", 10)).pack(side=tk.LEFT)
            tk.Button(row, text="\u2212", command=lambda w=word: self.remove(group, w), bg=BG, fg=TEXT,
                      activebackground=FIELD, activeforeground=TEXT, relief=tk.FLAT, bd=0, width=3, pady=0,
                      cursor="hand2", font=("Segoe UI", 10, "bold")).pack(side=tk.RIGHT)
        if not rows.winfo_children():
            tk.Frame(rows, bg=BG, height=1).pack()      # an emptied frame keeps its old height without this
        self.wheel(rows)

    def add(self, group):
        """Add what is typed in this box. False if it can't be added."""
        error = voice.add_to_group(self.app.settings, group, self.boxes[group].get())
        if error:
            self.say(error, RED)
            return False
        self.app.save_settings()
        self.boxes[group].delete(0, tk.END)
        for g in self.rows:                             # it may have moved here from another list
            self.show(g)
        self.reveal(group)
        self.changed()
        return True

    def add_typed(self):
        """Add whatever was typed without pressing +. False if something can't be added."""
        return all([self.add(g) for g in self.chosen() if self.boxes[g].get().strip()])

    def remove(self, group, word):
        voice.remove_word(self.app.settings, word)
        self.app.save_settings()
        self.show(group)
        self.changed()

    def lock(self, on):
        def walk(widget):
            for w in widget.winfo_children():
                if isinstance(w, (tk.Entry, tk.Button, tk.Checkbutton)):
                    w.config(state=tk.DISABLED if on else tk.NORMAL)
                walk(w)
        walk(self.inner)


class VoiceSetup(tk.Toplevel):
    """Three short texts to read, plus an extra one made from the user's own words."""
    QUIET_S, MAX_READ_S = 2.0, 60
    WIDTH = 560

    def __init__(self, app):
        super().__init__(app, bg=BG, padx=24, pady=18)
        self.app = app
        self.title("Voice Setup")
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.stage, self.stream = "idle", None          # idle, quiet, reading, checking
        self.blocks: list = []
        self.quiet: list = []                           # volumes of the silent room, from step 1
        self.step = 0
        mics, default = find_mics(refresh=app.stream is None)
        self.names = ["", *mics]
        self.mic = ttk.Combobox(self, state="readonly", font=("Segoe UI", 10),
                                values=[f"Windows default: {default or 'none'}", *mics])
        self.mic.current(self.names.index(app.settings["mic"]) if app.settings["mic"] in mics else 0)
        self.mic.bind("<<ComboboxSelected>>", lambda e: self.pick_mic())
        self.mic.pack(fill=tk.X, pady=(0, 14))
        self.count = tk.Label(self, bg=BG, fg=DIM, font=("Segoe UI", 9))
        self.count.pack(anchor="w")
        self.head = tk.Label(self, bg=BG, fg=TEXT, font=("Segoe UI", 13))
        self.head.pack(anchor="w")
        self.lists = WordLists(self, app, self.forget_text, self.say)      # only on the last page
        self.picked, self.written = {}, ""
        self.text = tk.Label(self, bg=FIELD, fg=TEXT, font=("Segoe UI", 12), wraplength=440, width=48,
                             justify=tk.LEFT, anchor="nw", padx=14, pady=12)
        self.text.pack(fill=tk.X, pady=(10, 8))
        self.update_idletasks()
        self.meter = VoiceLine(self, self.text.winfo_reqwidth())
        self.meter.pack()
        self.note = tk.Label(self, bg=BG, fg=DIM, font=("Segoe UI", 9), wraplength=460, justify=tk.LEFT)
        self.note.pack(anchor="w", pady=8)
        line = tk.Frame(self, bg=BG)
        line.pack(fill=tk.X)
        self.go = button(line, "Start", self.press, ACCENT)
        self.go.pack(side=tk.LEFT)
        self.next = button(line, "Skip", self.advance)
        self.next.pack(side=tk.LEFT, padx=8)
        self.show_step()

    @property
    def last(self):
        return self.step == len(voice.STEPS) - 1

    def passage(self):
        return self.written if self.last else voice.STEPS[self.step][2]

    def show_text(self):
        self.text.config(text=self.passage())
        if self.passage():
            self.text.pack(fill=tk.X, pady=(10, 8), before=self.note)
            self.meter.pack(before=self.note)
        else:                                           # the last page, before there is a text
            self.text.pack_forget()
            self.meter.pack_forget()

    def forget_text(self):
        """The words changed, so the text no longer fits."""
        self.written = ""
        self.show_text()
        self.go.config(text="Write my text")
        self.say(voice.STEPS[-1][1])

    def write_text(self):
        if not self.lists.add_typed():
            return
        self.picked = voice.pick(self.app.settings, self.lists.chosen())
        if not any(self.picked.values()):
            self.say("Tick one and add at least one entry, or press Finish.", RED)
            return
        self.stage = "writing"
        self.lock()
        self.go.config(text="Writing\u2026", state=tk.DISABLED)

        def work():
            try:
                text, note = self.app.pool.practice(self.picked), "Press Start and read it out loud."
            except DictationError as e:
                text, note = "", f"The AI couldn't write one ({e}) Here's a plain one. Press Start and read it out loud."
            self.app.ui.put(lambda: self.winfo_exists() and show(text, note))

        def show(text, note):
            self.written = voice.complete(self.picked, text)
            self.show_text()
            self.end(note, TEXT, go="Start")
        threading.Thread(target=work, daemon=True).start()

    def lock(self, on=True):
        self.mic.config(state=tk.DISABLED if on else "readonly")
        self.lists.lock(on)
        self.next.config(state=tk.DISABLED if on else tk.NORMAL)

    def show_step(self):
        title, how, _ = voice.STEPS[self.step]
        self.count.config(text="Extra (optional)" if self.last else f"Step {self.step + 1} of {len(voice.STEPS) - 1}")
        self.head.config(text=title)
        if self.last:
            self.lists.pack(fill=tk.X, pady=(10, 0), before=self.note)
        self.show_text()
        self.go.config(text="Write my text" if self.last else "Start", state=tk.NORMAL)
        self.next.config(text="Finish" if self.last else "Skip")
        if self.step == 0:
            how += " Recordings go to your provider to be checked and aren't saved here."
        self.say(how)

    def advance(self):
        if self.stage != "idle":
            return
        if self.last:
            self.close()
        else:
            self.step += 1
            self.show_step()

    def say(self, text, color=DIM):
        self.note.config(text=text, fg=color)

    def pick_mic(self):
        self.mic.selection_clear()
        self.app.settings["mic"] = self.names[self.mic.current()]
        self.quiet = []
        self.save()

    def press(self):
        if self.stage == "idle":
            if self.passage():
                self.start()
            else:
                self.write_text()
        elif self.stage == "reading":
            self.finish()

    def start(self):
        if self.app.phase != "idle":
            self.say("Finish your dictation first.", RED)
            return
        self.save()
        self.blocks = blocks = []
        try:
            self.stream, self.using = open_mic(self.app.settings["mic"], blocks.append)
        except Exception as e:  # noqa: BLE001
            print("microphone:", e)
            self.stop_mic()
            self.say("Can't open the microphone.", RED)
            return
        self.lock()
        self.split = 10                                 # opening a mic often makes a click
        if self.step == 0:
            self.stage = "quiet"
            self.go.config(text="Wait\u2026", state=tk.DISABLED)
            self.say(f"Shh, stay quiet\u2026 Listening to your room with {self.using}.")
        else:
            self.read()
        self.tick()

    def read(self):
        self.stage = "reading"
        self.go.config(text="Done", state=tk.NORMAL)
        self.say("Read it out loud now, then press Done.", TEXT)

    def tick(self):
        if self.stage not in ("quiet", "reading"):
            return
        seconds = len(self.blocks) * BLOCK / SAMPLE_RATE
        level = max((volume(b) for b in self.blocks[-4:]), default=0.0)
        self.meter.draw(level, min(self.app.settings["min_level"], 0.004))      # not set yet on a first run
        if self.stage == "quiet" and seconds >= self.QUIET_S:
            self.split = len(self.blocks)
            self.quiet = [volume(b) for b in self.blocks[10:self.split]]
            self.read()
        elif self.stage == "reading" and seconds >= self.MAX_READ_S:
            self.finish()
            return
        self.after(33, self.tick)

    def stop_mic(self):
        stream, self.stream = self.stream, None
        if stream:
            try:
                stream.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    def finish(self):
        self.stop_mic()
        self.stage = "checking"
        self.meter.reset()
        self.go.config(text="Checking\u2026", state=tk.DISABLED)
        blocks, self.blocks = self.blocks[self.split:], []
        levels = [volume(b) for b in blocks]
        result = voice.measure(self.quiet or levels, levels)
        if result == "silent":
            self.end(f"No sound came from {self.using}. It may be muted: check the mute button, and on a "
                     "headset swing the mic arm down. Or pick another microphone above.", RED)
            return
        if result == "noisy":
            self.end("That was too soft to tell apart from the room. Try a little louder." if self.step == 1 else
                     f"Your voice wasn't much louder than the room on {self.using}. Move closer, "
                     "or pick another microphone above.", RED)
            return
        settings = self.app.settings
        if self.step == 0:
            settings["min_level"], settings["noise_ratio"] = result
        elif self.step == 1:                            # only ever makes it more sensitive
            settings["min_level"] = min(settings["min_level"], result[0])
            settings["noise_ratio"] = min(settings["noise_ratio"], result[1])
        self.save()
        audio, step, passage, words = np.concatenate(blocks), self.step, self.passage(), [w for g in self.picked.values() for w in g]

        def work():
            try:
                outcome = self.check(step, passage, words, self.app.pool.transcribe(audio))
            except DictationError as e:
                outcome = f"Couldn't check the words: {e}", RED
            self.app.ui.put(lambda: self.winfo_exists() and self.end(*outcome))
        threading.Thread(target=work, daemon=True).start()

    def check(self, step, passage, words, heard):
        """(message, colour, misheard words) for what the provider heard. Runs in the background."""
        if step == 2:
            text = self.app.pool.edit(heard) if heard else ""
            good = "friday" in text.lower() and not any(w in text.lower() for w in ("tuesday", "cut that", "think", "what else"))
            if good:
                return f"It wrote: {text}", GREEN
            return f"It wrote: {text or 'nothing'}\nThat's not quite right. Try again, a bit slower.", RED
        if step == 3:
            results = voice.misheard(words, passage, heard)
            if voice.match(passage, heard) < 0.5 or not results:
                return "I didn't catch enough of that. Try again, a bit slower.", RED
            learned = [f"\u201c{h}\u201d means {w}" for w, h in results.items() if h]
            unsure = [w for w in words if w not in results]
            said = "Learned: " + ", ".join(learned) + "." if learned else "It got your words right."
            if unsure:
                said += f" Not sure about: {', '.join(unsure)}."
            return said, GREEN, results
        score = voice.match(passage, heard)
        if score >= 0.85:
            return f"Got it. It understood {score:.0%} of the words.", GREEN
        return f"It only understood {score:.0%} of the words. Try again closer to the mic.", RED

    def end(self, text, color, results=None, go="Try again"):
        self.stage = "idle"
        self.lock(False)
        self.go.config(text=go, state=tk.NORMAL)
        self.next.config(text="Finish" if self.last else "Next" if color == GREEN else "Skip", state=tk.NORMAL)
        if results:
            heard = self.app.settings["heard_as"] | results
            self.app.settings["heard_as"] = {w: h for w, h in heard.items() if h}
            self.save()
        self.say(text, color)

    def save(self):
        settings = self.app.settings
        settings["voice_done"] = True
        self.app.save_settings()

    def close(self):
        self.stop_mic()
        self.stage = "idle"
        self.save()
        self.destroy()


class Dictionary(tk.Toplevel):
    """Words to spell right, and phrases that turn into other text."""

    def __init__(self, app):
        super().__init__(app, bg=BG, padx=24, pady=18)
        self.app = app
        self.title("Dictionary")
        self.resizable(False, False)
        tk.Label(self, text="Add to your dictionary", bg=BG, fg=TEXT, font=("Segoe UI", 13)).pack(anchor="w")
        form = tk.Frame(self, bg=BG)
        form.pack(fill=tk.X, pady=(10, 0))
        form.columnconfigure(1, weight=1)
        self.say_box, self.write_box = field(form, width=42), field(form, width=42)
        for row, (text, box) in enumerate((("When I say (optional)", self.say_box), ("Write", self.write_box))):
            tk.Label(form, text=text, bg=BG, fg=TEXT, font=("Segoe UI", 10)).grid(row=row, column=0, sticky="w")
            box.grid(row=row, column=1, sticky="ew", padx=8, pady=3, ipady=5)
            box.bind("<Return>", lambda e: self.add())
        button(form, "Add", self.add, ACCENT).grid(row=1, column=2)
        self.note = tk.Label(self, bg=BG, fg=DIM, font=("Segoe UI", 9))
        self.note.pack(anchor="w", pady=(6, 0))
        self.tell("For a name, fill in only Write. For a shortcut, fill in both.", DIM)
        tk.Frame(self, bg=FIELD, height=1).pack(fill=tk.X, pady=(8, 10))
        line = tk.Frame(self, bg=BG)
        line.pack(fill=tk.BOTH)
        self.list = tk.Listbox(line, height=9, width=64, bg=FIELD, fg=TEXT, relief=tk.FLAT, highlightthickness=0,
                               selectbackground=ACCENT, selectforeground=TEXT, activestyle="none",
                               font=("Segoe UI", 10))
        bar = ttk.Scrollbar(line, command=self.list.yview)
        self.list.config(yscrollcommand=bar.set)
        self.list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        bar.pack(side=tk.RIGHT, fill=tk.Y)
        self.list.bind("<Delete>", lambda e: self.remove())
        button(self, "Remove selected", self.remove).pack(anchor="w", pady=(10, 0))
        self.refresh()
        self.write_box.focus_set()

    def tell(self, text, color=RED):
        self.note.config(text=text, fg=color)

    def refresh(self):
        settings = self.app.settings
        self.entries = [("words", w) for w in settings["words"]] + [("replacements", r)
                                                                   for r in settings["replacements"]]
        self.list.delete(0, tk.END)
        for kind, entry in self.entries:
            text = entry if kind == "words" else f"{entry[0]}  \u2192  {' '.join(entry[1].split())}"
            self.list.insert(tk.END, "  " + (text if len(text) < 75 else text[:74] + "\u2026"))

    def add(self):
        error = voice.add_entry(self.app.settings, self.say_box.get(), self.write_box.get())
        if error:
            self.tell(error)
            return
        self.app.save_settings()
        for box in (self.say_box, self.write_box):
            box.delete(0, tk.END)
        self.tell("Added.", DIM)
        self.refresh()
        self.list.see(tk.END)

    def remove(self):
        if not self.list.curselection():
            self.tell("Pick an entry in the list first.")
            return
        kind, entry = self.entries[self.list.curselection()[0]]
        settings = self.app.settings
        if kind == "words":
            voice.remove_word(settings, entry)
        else:
            settings[kind] = [e for e in settings[kind] if e != entry]
        self.app.save_settings()
        self.tell("Removed.", DIM)
        self.refresh()


class FixLast(tk.Toplevel):
    """Shows the last dictation so the user can correct it. Corrections guide later ones."""

    def __init__(self, app, said, wrote):
        super().__init__(app, bg=BG, padx=24, pady=18)
        self.app, self.said = app, said
        self.title("Fix last result")
        self.resizable(False, False)
        tk.Label(self, text="What you said", bg=BG, fg=DIM, font=("Segoe UI", 9)).pack(anchor="w")
        self.box(said, 4, DIM).config(state=tk.DISABLED)
        tk.Label(self, text="What it should have written", bg=BG, fg=TEXT, font=("Segoe UI", 13)).pack(anchor="w")
        self.wanted = self.box(wrote, 5, TEXT)
        self.wanted.focus_set()
        tk.Label(self, text="Saved on this PC, and sent to your provider with later dictations as an example.",
                 bg=BG, fg=DIM, font=("Segoe UI", 9)).pack(anchor="w", pady=(0, 8))
        line = tk.Frame(self, bg=BG)
        line.pack(fill=tk.X)
        button(line, "Learn this", self.learn, ACCENT).pack(side=tk.LEFT)
        count = len(app.settings["corrections"])
        if count:
            button(line, f"Forget all {count}", self.forget).pack(side=tk.RIGHT)

    def box(self, text, height, color):
        box = tk.Text(self, height=height, width=54, wrap=tk.WORD, bg=FIELD, fg=color, relief=tk.FLAT,
                      insertbackground=TEXT, font=("Segoe UI", 11), padx=10, pady=8)
        box.insert("1.0", text)
        box.pack(fill=tk.X, pady=(6, 12))
        return box

    def learn(self):
        wanted = voice.collapse(self.app.settings["replacements"], self.wanted.get("1.0", "end-1c").strip())
        voice.add_correction(self.app.settings, self.said, wanted)
        self.app.save_settings()
        self.destroy()

    def forget(self):
        self.app.settings["corrections"] = []
        self.app.save_settings()
        self.destroy()


class DictationStation(tk.Tk):
    def __init__(self):
        super().__init__()
        dark_dropdown(self)
        self.title("DictationStation")
        self.configure(bg=BG)
        self.resizable(False, False)
        icon = os.path.join(APP_DIR, "icon.ico")
        if os.path.exists(icon):
            self.iconbitmap(default=icon)
        self.head = tk.Label(self, bg=BG, fg=TEXT, font=("Segoe UI", 13))
        self.head.pack(padx=28, pady=(20, 4))
        tk.Label(self, text="Double-tap again to insert the text at your cursor.\nMinimise this window to "
                            "keep it running. Close it to quit.\nSpeech is sent to the providers you connect.",
                 bg=BG, fg=DIM, font=("Segoe UI", 9)).pack(padx=28, pady=(0, 12))
        self.api = tk.Canvas(self, width=58, height=58, bg=BG, highlightthickness=0, cursor="hand2",
                             takefocus=1)
        self.circle = self.api.create_oval(4, 4, 54, 54, width=0, fill=GREY)
        self.api.create_text(29, 29, text="API", fill=TEXT, font=("Segoe UI", 11, "bold"))
        self.api.pack()
        for event in ("<Button-1>", "<Return>", "<space>"):
            self.api.bind(event, lambda e: self.setup_key())
        self.api_note = tk.Label(self, bg=BG, fg=DIM, font=("Segoe UI", 9))
        self.api_note.pack(pady=(2, 10))
        line = tk.Frame(self, bg=BG)
        line.pack(pady=(0, 20))
        button(line, "Voice setup", self.voice_setup).pack(side=tk.LEFT, padx=4)
        button(line, "Dictionary", self.open_dictionary).pack(side=tk.LEFT, padx=4)
        self.fix = button(line, "Fix last result", self.fix_last)
        self.fix.config(state=tk.DISABLED)
        self.fix.pack(side=tk.LEFT, padx=4)
        self.overlay = Overlay(self, on_user_edit=self._on_overlay_edit)
        self.target_hwnd = None
        self.ui: queue.Queue = queue.Queue()        # Tk may only be touched from this thread
        self.phase = "idle"                         # idle, recording, finishing, waiting (for a click)
        self.insert_now = False
        self.session = self.stream = None
        self.hide_job = None
        self.keys = Hotkeys(lambda: self.ui.put(self.toggle), lambda: self.ui.put(self.cancel),
                            lambda: self.phase != "idle")
        self.keys.start()
        self.keys.ready.wait(5)
        if not self.keys.ok:
            raise DictationError("Windows refused the keyboard shortcut.")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.key_window = None
        self.voice_window = None
        self.settings = voice.load()
        self.pool = Pool()
        self.teach_pool()
        self.last = None                            # (speech, text) of the last dictation, in memory only
        self.fix_window = self.dictionary = None
        self.status: dict = {}                      # provider id -> (colour, note)
        for p in PROVIDERS:
            key = load_key(p)
            if key:
                self.connect(Client(p, key))
        self.show_status()
        self._pump()

    def connect(self, client, color=AMBER, note="Checking\u2026"):
        """Use this provider. Without a known result, its key is tested in the background."""
        self.pool.clients[client.provider.id] = client
        self.pool.clear_rest(client.provider.id)
        self.set_status(client.provider, color, note)
        if color == AMBER:
            threading.Thread(target=self._check_key, args=(client,), daemon=True).start()

    def disconnect(self, provider):
        self.pool.clients.pop(provider.id, None)
        self.pool.clear_rest(provider.id)
        self.status.pop(provider.id, None)
        self.show_status()

    def _check_key(self, client):
        color, note = GREEN, "Connected"
        try:
            client.check()
        except DictationError as e:
            color, note = RED, str(e)
        self.ui.put(lambda: self.pool.clients.get(client.provider.id) is client
                    and self.set_status(client.provider, color, note))

    def set_status(self, provider, color, note):
        self.status[provider.id] = (color, note)
        self.show_status()

    def show_status(self):
        """The circle: grey = no key, green = ready, amber = needs a look, red = nothing works."""
        colors = [color for color, _ in self.status.values()]
        names = [p.name for p in PROVIDERS if self.status.get(p.id, (None,))[0] == GREEN]
        problem = next((note for color, note in self.status.values() if color == RED), None)
        ready = "Connected: " + ", ".join(names)
        if not colors:
            color, note = GREY, "Not connected"
        elif AMBER in colors:
            color, note = AMBER, "Checking\u2026"
        elif not names:
            color, note = RED, problem + " Click to fix."
        elif problem:
            color, note = AMBER, f"{ready}. {problem}"
        else:
            color, note = GREEN, ready
        self.api.itemconfig(self.circle, fill=color)
        self.api_note.config(text=note)
        self.head.config(text="Double-tap right Alt and speak" if colors
                         else "Click the API circle to set up your key")
        if self.key_window and self.key_window.winfo_exists():
            self.key_window.refresh()

    def setup_key(self):
        if self.key_window and self.key_window.winfo_exists():
            self.key_window.lift()
        else:
            self.key_window = KeySetup(self)

    def voice_setup(self):
        if not self.pool.clients:
            self.setup_key()
        elif self.voice_window and self.voice_window.winfo_exists():
            self.voice_window.lift()
        else:
            if self.dictionary and self.dictionary.winfo_exists():
                self.dictionary.destroy()
            self.voice_window = VoiceSetup(self)

    def teach_pool(self):
        self.pool.words = tuple(self.settings["words"])
        self.pool.spellings = voice.spellings(self.settings)
        self.pool.replacements = tuple(self.settings["replacements"])
        self.pool.examples = voice.examples(self.settings)

    def save_settings(self):
        self.teach_pool()
        try:
            voice.save(self.settings)
        except OSError as e:
            print("saving settings failed:", e)

    def open_dictionary(self):
        if self.voice_window and self.voice_window.winfo_exists():
            self.voice_window.close()               # both edit the word list
        if self.dictionary and self.dictionary.winfo_exists():
            self.dictionary.lift()
        else:
            self.dictionary = Dictionary(self)

    def fix_last(self):
        if self.fix_window and self.fix_window.winfo_exists():
            self.fix_window.destroy()
        self.fix_window = FixLast(self, *self.last)

    def remember(self, said, wrote):
        self.last = said, wrote
        self.fix.config(state=tk.NORMAL)

    def _pump(self):
        try:
            while True:
                try:
                    job = self.ui.get_nowait()
                except queue.Empty:
                    break
                try:
                    job()
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
        finally:
            self.after(20, self._pump)

    def _own_hwnds(self) -> set:
        return {user32.GetAncestor(self.winfo_id(), 2), self.overlay.hwnd}

    def _on_overlay_edit(self):
        if self.phase == "recording":
            self._stop_mic()
            self.overlay.listen(False)
            self.overlay.set_status("Editing", ACCENT, "double-tap right Alt: insert   Esc: discard")
        elif self.phase == "waiting":
            self.overlay.set_status("Editing — click where you want the text", ACCENT,
                                    "double-tap right Alt: insert   Esc: discard")

    def _restore_target(self):
        """Return focus to the window that was active before the user clicked into the overlay."""
        fg = user32.GetForegroundWindow()
        if fg in self._own_hwnds() and self.target_hwnd and user32.IsWindow(self.target_hwnd):
            user32.SetForegroundWindow(self.target_hwnd)
            time.sleep(0.06)

    def toggle(self):
        if self.phase == "idle":
            setup = self.voice_window
            if setup and setup.winfo_exists() and setup.stage != "idle":
                return                              # the mic is busy with Voice Setup
            self.start()
        elif self.phase == "recording":
            self.finish()
        elif self.phase == "waiting":
            if self.overlay.edited_by_user or user32.GetForegroundWindow() in self._own_hwnds():
                self.insert_now = True
            elif text_box_selected() is False:      # the user moved on: drop this text, don't paste it later
                self.cancel()
                self.start()
            else:
                self.insert_now = True

    def start(self):
        if self.hide_job:
            self.after_cancel(self.hide_job)
            self.hide_job = None
        if not self.pool.clients:
            self.overlay.set_editable(False)
            self.overlay.set_text("", force=True)
            self.message("No API key yet. Click the API circle in the DictationStation window.")
            return
        fg = user32.GetForegroundWindow()
        if fg and fg not in self._own_hwnds():
            self.target_hwnd = fg
        self.overlay.edited_by_user = False
        self.overlay.set_editable(True)
        self.overlay.set_text("", force=True)
        self.overlay.set_status("Starting\u2026", DIM)
        self.overlay.show()
        self.update_idletasks()
        # Browsers only start telling what is selected after being asked once
        threading.Thread(target=text_box_selected, daemon=True).start()
        session = Session(self.pool, dict(self.settings), lambda text, pending: self.ui.put(
            lambda: self.session is session and self.overlay.set_text(text, pending)))
        try:
            sound = collections.deque([0.0], maxlen=4)      # volume of the last 0.12 s

            def hear(block):
                session.feed(block)
                sound.append(volume(block))
            self.stream, _ = open_mic(self.settings["mic"], hear)
        except Exception as e:  # noqa: BLE001
            print("microphone:", e)
            session.cancel()
            self._stop_mic()
            self.message("Can't open the microphone.")
            return
        self.session, self.phase = session, "recording"
        self.overlay.set_status("Listening (saving mode)" if session.saving else "Listening")
        self.overlay.listen()
        self._animate(session, sound)

    def _animate(self, session, sound):
        if self.session is session and self.phase == "recording" and self.overlay.wave:
            self.overlay.wave.draw(max(list(sound)), self.settings["min_level"])
            self.after(33, lambda: self._animate(session, sound))

    def _stop_mic(self):
        stream, self.stream = self.stream, None
        if stream:
            try:
                stream.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    def finish(self):
        self.phase = "finishing"
        self._stop_mic()
        self.overlay.listen(False)
        manual_text = self.overlay.get_text().strip() if self.overlay.edited_by_user else None
        self.overlay.set_status("Inserting\u2026" if manual_text is not None else "Finishing\u2026", DIM)
        threading.Thread(target=self._deliver, args=(self.session, manual_text), daemon=True).start()

    def _deliver(self, session, manual_text=None):
        note = None
        try:
            if manual_text is not None:
                with session._lock:
                    said = "\n".join(x for x in session.lines if x != MISSED_MARKER)
                session.cancel()
                if not manual_text:
                    note = "Nothing to insert."
                else:
                    if said:
                        self.ui.put(lambda: self.remember(said, manual_text))
                    note = self._insert(session, manual_text, manual=True)
            else:
                text, clean = session.finish()
                if session.cancelled:
                    return
                if clean and session.lines and not session.missed:
                    said = "\n".join(session.lines)
                    self.ui.put(lambda: self.remember(said, text))
                if not text and session.missed:
                    note = f"Your speech couldn't be read. {session.problem}"
                elif not text:
                    note = "Nothing to insert." if session.lines else "I didn't hear anything. Is your mic muted?"
                elif clean:
                    note = self._insert(session, text)
                    if session.missed and not session.cancelled:
                        note = note or f"Some speech was missed. {session.problem}"
                else:
                    paster.leave(text)
                    note = "Clean-up failed. Your raw words are on the clipboard."
        except Exception as e:  # noqa: BLE001
            print("dictation failed:", repr(e))
            note = str(e) if isinstance(e, DictationError) else "Something went wrong. See app.log in the .dictationstation folder."
        self.ui.put(lambda: self._end(session, note))

    def _insert(self, session, text, manual=False):
        """Paste, but if no text box is selected, wait until the user clicks one. Returns a problem to show."""
        self._restore_target()
        if text_box_selected() is False:
            time.sleep(0.2)                         # it may have been changing just then
            if text_box_selected() is False:
                waited = self._wait_for_click(session, text, manual=manual)
                if waited is None:
                    if self.session is not session or (session.cancelled and not manual):
                        return None
                    paster.leave(text)
                    return "No text box was clicked. Your text is on the clipboard."
                text = waited
                if not text:
                    self.ui.put(self.overlay.hide)
                    return "Nothing to insert."
                self._restore_target()
        self.ui.put(self.overlay.hide)
        paste(text)
        return None

    def _wait_for_click(self, session, text, manual=False) -> str | None:
        """Return final text once a text box was clicked or the shortcut was used, or None on timeout/cancel."""
        def show():
            if self.session is session:
                self.insert_now, self.phase = False, "waiting"
                self.overlay.set_editable(True)
                self.overlay.set_text(text)
                self.overlay.set_status("Click where you want the text",
                                        hint="double-tap right Alt: new dictation   Esc: discard")
                self.overlay.show(top=True)
        self.ui.put(show)
        button = 2 if user32.GetSystemMetrics(23) else 1        # the main one, also when they are swapped
        end, was_down = time.monotonic() + CLICK_WAIT_S, False
        own = self._own_hwnds()
        while time.monotonic() < end and (manual or not session.cancelled) and self.session is session:
            if self.phase == "waiting" and self.insert_now:
                return self.overlay.manual_text.strip() if self.overlay.edited_by_user else text
            down = bool(user32.GetAsyncKeyState(button) & 0x8000)
            if was_down and not down:
                selected = False
                for _ in range(4):                  # give the app a moment to select the box
                    time.sleep(0.12)
                    if user32.GetForegroundWindow() in own:
                        selected = False            # user clicked inside our own popup to edit
                        break
                    selected = text_box_selected()
                    if selected or (not manual and session.cancelled):
                        break
                if selected is not False and (manual or not session.cancelled):
                    return self.overlay.manual_text.strip() if self.overlay.edited_by_user else text
            was_down = down
            time.sleep(0.01)
        return None

    def _end(self, session, note):
        if self.session is not session:
            return
        self.session, self.phase = None, "idle"
        if note:
            self.message(note)

    def cancel(self):
        if self.phase == "idle":
            return
        self._stop_mic()
        self.session.cancel()
        self.session, self.phase = None, "idle"
        self.overlay.hide()
        self._restore_target()

    def message(self, text):
        """The first sentence goes on top, the rest below it."""
        head, _, rest = text.partition(". ")
        if "usage limit" in rest and len(self.pool.clients) == 1:
            rest += " Click the API circle to add a second provider, or try again later."
        self.overlay.listen(False)
        self.overlay.set_editable(False)
        self.overlay.set_text(rest, force=True)
        self.overlay.set_status(head.rstrip("."), RED)
        self.overlay.show()
        self.hide_job = self.after(8000 if rest else 3500, self.overlay.hide)

    def close(self):
        self._stop_mic()
        self.keys.stop()
        paster.wipe()
        self.destroy()


def self_test():
    """Used by the build: opens everything the packed app needs, then exits. Nothing is recorded or sent."""
    code = 1
    try:
        import win32timezone  # noqa: F401  pywin32 needs it to read saved keys
        app = DictationStation()
        try:
            find_mics(refresh=True)
        except sd.PortAudioError:
            pass  # a build machine has no microphone
        KeySetup(app)
        Dictionary(app)
        app.update()
        text_box_selected()
        code = 0
    except Exception:
        traceback.print_exc()
    os._exit(code)


def main():
    if "--self-test" in sys.argv:
        self_test()
    # Its own taskbar identity; otherwise Windows shows the Python icon when it runs from source
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    mutex = kernel32.CreateMutexW(None, False, "DictationStation")
    already_running = ctypes.get_last_error() == 183
    try:
        if already_running:
            raise DictationError("DictationStation is already running.")
        app = DictationStation()
    except DictationError as e:
        user32.MessageBoxW(None, str(e), "DictationStation", 0x40)
        return
    app.mainloop()
    kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
