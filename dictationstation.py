"""Dictation anywhere in Windows: double-tap right Alt, speak, double-tap again.

The text is built live in a small overlay and pasted where the cursor is. Spoken
commands such as "cut that" or "add a comma here" are applied, not typed.
Esc throws the dictation away. Close the DictationStation window to quit.
"""
import ctypes
import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from ctypes import wintypes
from tkinter import ttk

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if sys.stdout is None or sys.stderr is None:        # started with pythonw: no console
    _log = open(os.path.join(APP_DIR, "app.log"), "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

import numpy as np
import sounddevice as sd
import win32clipboard
import win32con

import voice
from providers import (PROVIDERS, SAMPLE_RATE, Client, DictationError, Pool, clean_segment, delete_key,
                       load_key, opencode_key, save_key, saved_key)

BLOCK = SAMPLE_RATE * 30 // 1000        # 30 ms of audio
SEGMENT_PAUSE_S = 0.6                   # a pause this long sends what was said so far
MAX_SEGMENT_S = 25
MIN_SPEECH_S = 0.15
LOCAL_WHISPER = "base.en"               # offline backup, if openai-whisper is installed
LIVE_EDIT_GAP_S = 3.0                   # at most one live clean-up per this long (rate limits)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


# ------------------------------------------------------------------ keyboard
VK_ESCAPE, VK_RMENU, VK_MASK = 0x1B, 0xA5, 0xE8     # 0xE8 is an unassigned key
WM_KEYUP, WM_SYSKEYUP = 0x0101, 0x0105


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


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
        self._tap = DoubleTap()
        self._esc_down = False

    def run(self):
        self._proc = HOOKPROC(self._on_key)         # keep a reference: Windows calls it later
        self._hook = user32.SetWindowsHookExW(13, self._proc, kernel32.GetModuleHandleW(None), 0)
        self.ok = bool(self._hook)
        self.ready.set()
        msg = wintypes.MSG()
        while self.ok and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass

    def _on_key(self, code, wparam, lparam):
        if code == 0:
            vk = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT))[0].vkCode
            up = wparam in (WM_KEYUP, WM_SYSKEYUP)
            if vk == VK_ESCAPE and (self._esc_down or self.escape_active()):
                if not up and not self._esc_down:
                    self.on_escape()
                self._esc_down = not up
                return 1                            # the app underneath doesn't see this Esc
            if vk != VK_MASK:
                if vk == VK_RMENU and not up and self._tap.down_at is None:
                    # A lone Alt tap opens the menu bar in many apps; a dummy key prevents that.
                    user32.keybd_event(VK_MASK, 0, 0, 0)
                    user32.keybd_event(VK_MASK, 0, 2, 0)
                if self._tap.key(vk == VK_RMENU, up, time.monotonic()):
                    self.on_toggle()
        return user32.CallNextHookEx(None, code, wparam, lparam)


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


def write_clipboard(text: str, private: bool = False):
    _open_clipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        if private:                                 # keep it out of Win+V history
            fmt = win32clipboard.RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing")
            win32clipboard.SetClipboardData(fmt, b"\0")
    finally:
        win32clipboard.CloseClipboard()


def paste(text: str):
    """Paste into the focused app, then put back any text that was on the clipboard."""
    old = read_clipboard()
    write_clipboard(text.replace("\r\n", "\n").replace("\n", "\r\n"), private=True)
    seq = win32clipboard.GetClipboardSequenceNumber()
    deadline = time.monotonic() + 2                 # a held modifier would change Ctrl+V
    while time.monotonic() < deadline and any(
            user32.GetAsyncKeyState(k) & 0x8000 for k in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
        time.sleep(0.02)
    for vk, flags in ((0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)):
        user32.keybd_event(vk, 0, flags, 0)
    if old is not None:
        time.sleep(0.7)                             # slow apps read the clipboard late
        if win32clipboard.GetClipboardSequenceNumber() == seq:
            write_clipboard(old, private=True)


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
def find_mics(refresh: bool) -> tuple[dict, str]:
    """({name: device index}, name of the Windows default). Refresh only while no mic is open."""
    if refresh:
        sd._terminate()                 # otherwise mics plugged in after the start are never seen
        sd._initialize()
    for api in sd.query_hostapis():
        if "WASAPI" in api["name"]:
            devices = {i: sd.query_devices(i) for i in api["devices"]}
            mics = {d["name"]: i for i, d in devices.items() if d["max_input_channels"]}
            default = devices.get(api["default_input_device"])
            return mics, default["name"] if default else ""
    return {}, ""


def open_mic(name: str, on_block):
    """Start the named mic, or the Windows default if it's gone. Returns (stream, its name)."""
    mics, default = find_mics(refresh=True)
    name = name if name in mics else default
    options = {}
    if name:
        options = {"device": mics[name], "extra_settings": sd.WasapiSettings(auto_convert=True)}
    stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=BLOCK,
                            callback=lambda data, *_: on_block(data[:, 0].copy()), **options)
    try:
        stream.start()
    except Exception:
        stream.close()
        raise
    return stream, name or "your microphone"


def volume(block: np.ndarray) -> float:
    return float(np.sqrt(np.mean(block ** 2)))


class Session:
    """One dictation. feed() takes audio; finish() returns (text, cleaned_up)."""

    def __init__(self, pool, settings, on_text=lambda text, pending: None):
        self.pool, self.settings, self.on_text = pool, settings, on_text
        self.cancelled = False
        self.lines: list[str] = []
        self.edited, self.edited_lines = "", 0
        self._block_q: queue.Queue = queue.Queue()
        self._segments: queue.Queue = queue.Queue()
        self._changed = threading.Event()
        self._done = False
        self._workers = [threading.Thread(target=t, daemon=True)
                         for t in (self._split_loop, self._speech_loop, self._edit_loop)]
        for t in self._workers:
            t.start()

    def feed(self, block: np.ndarray):
        self._block_q.put(block)

    def cancel(self):
        self.cancelled = True
        self._block_q.put(None)
        self._changed.set()

    def finish(self) -> tuple[str, bool]:
        self._block_q.put(None)
        self._workers[0].join()
        self._workers[1].join()
        self._done = True
        self._changed.set()
        self._workers[2].join()
        if self.cancelled or not self.lines:
            return "", True
        if self.edited_lines < len(self.lines):
            try:
                self._edit()
            except DictationError as e:
                print("clean-up failed:", e)
                return " ".join(self.lines), False
        return self.edited, True

    def _split_loop(self):
        """Cut the audio into segments at pauses."""
        block_s = BLOCK / SAMPLE_RATE
        noise = self.settings["min_level"] / self.settings["noise_ratio"]
        buf, speech_s, quiet_s = [], 0.0, 0.0
        while (block := self._block_q.get()) is not None:
            level = volume(block)
            loud = level > max(self.settings["min_level"], noise * self.settings["noise_ratio"])
            if not loud:
                noise = 0.95 * noise + 0.05 * level
            buf.append(block)
            speech_s += block_s * loud
            quiet_s = 0.0 if loud else quiet_s + block_s
            if speech_s == 0:
                buf = buf[-12:]                     # keep a little lead-in before the first word
            elif quiet_s >= SEGMENT_PAUSE_S or len(buf) * block_s >= MAX_SEGMENT_S:
                self._send(buf, speech_s)
                buf, speech_s, quiet_s = [], 0.0, 0.0
        self._send(buf, speech_s)
        self._segments.put(None)

    def _send(self, buf, speech_s):
        if speech_s >= MIN_SPEECH_S:
            self._segments.put(np.concatenate(buf))

    def _speech_loop(self):
        while (audio := self._segments.get()) is not None:
            if self.cancelled:
                continue
            try:
                text = self.pool.transcribe(audio, " ".join(self.lines))
            except DictationError as e:
                print("speech failed, trying local Whisper:", e)
                try:
                    text = transcribe_offline(audio)
                except Exception as e2:  # noqa: BLE001
                    print("local Whisper failed:", e2)
                    text = "[missed speech]"
            if text:
                self.lines.append(text)
                self._show()
                self._changed.set()

    def _edit_loop(self):
        """Live clean-up. Always works from everything said, so later commands can fix early text."""
        last = 0.0
        while not self._done and not self.cancelled:
            self._changed.wait()
            self._changed.clear()
            while not self._done and not self.cancelled and time.monotonic() - last < LIVE_EDIT_GAP_S:
                time.sleep(0.05)
            if self._done or self.cancelled or self.edited_lines == len(self.lines):
                continue
            last = time.monotonic()
            try:
                self._edit(live=True)
            except DictationError as e:
                print("live clean-up skipped:", e)      # finish() tries again

    def _edit(self, live=False):
        n = len(self.lines)
        self.edited = self.pool.edit("\n".join(self.lines[:n]), live)
        self.edited_lines = n
        self._show()

    def _show(self):
        if not self.cancelled:
            self.on_text(self.edited, " ".join(self.lines[self.edited_lines:]))


# ------------------------------------------------------------------ windows
BG, TEXT, DIM, ACCENT, RED = "#1f1e1d", "#f2efe9", "#9b968e", "#d97757", "#e07070"
GREEN, AMBER, GREY = "#4fa873", "#b07d2b", "#5a5651"
FIELD = "#2f2d2b"


def button(parent, text, command, color="#3a3836"):
    return tk.Button(parent, text=text, command=command, bg=color, fg=TEXT, activebackground=color,
                     activeforeground=TEXT, relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
                     font=("Segoe UI", 9))


class Overlay(tk.Toplevel):
    """Floating draft. It never takes focus, so the cursor stays in the user's app."""
    W, H = 640, 170

    def __init__(self, master):
        super().__init__(master, bg=BG)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        top = tk.Frame(self, bg=BG)
        top.pack(fill=tk.X, padx=16, pady=(12, 4))
        self.dot = tk.Label(top, text="\u25cf", bg=BG, fg=ACCENT, font=("Segoe UI", 12))
        self.dot.pack(side=tk.LEFT)
        self.status = tk.Label(top, bg=BG, fg=TEXT, font=("Segoe UI", 10))
        self.status.pack(side=tk.LEFT, padx=6)
        tk.Label(top, text="double-tap right Alt: insert   Esc: discard", bg=BG, fg=DIM,
                 font=("Segoe UI", 9)).pack(side=tk.RIGHT)
        self.body = tk.Text(self, bg=BG, fg=TEXT, relief=tk.FLAT, wrap=tk.WORD, font=("Segoe UI", 12),
                            highlightthickness=0, padx=16, pady=2, state=tk.DISABLED, takefocus=0)
        self.body.tag_configure("pending", foreground=DIM)
        self.body.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        self.hide()
        self.update_idletasks()
        hwnd = user32.GetAncestor(self.winfo_id(), 2)
        style = user32.GetWindowLongW(hwnd, -20)
        user32.SetWindowLongW(hwnd, -20, style | 0x08000000 | 0x80)     # no-activate, not in Alt+Tab

    def show(self):
        x = (self.winfo_screenwidth() - self.W) // 2
        self.geometry(f"{self.W}x{self.H}+{x}+{self.winfo_screenheight() - self.H - 90}")

    def hide(self):
        self.geometry(f"{self.W}x{self.H}+-9000+-9000")     # moving it avoids focus changes

    def set_status(self, text, color=ACCENT):
        self.status.config(text=text)
        self.dot.config(fg=color)

    def set_text(self, text, pending=""):
        self.body.config(state=tk.NORMAL)
        self.body.delete("1.0", tk.END)
        self.body.insert(tk.END, text)
        if pending:
            self.body.insert(tk.END, (" " if text else "") + pending, "pending")
        self.body.config(state=tk.DISABLED)
        self.body.see(tk.END)


def dark_dropdown(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=TEXT, arrowcolor=TEXT,
                    bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD, padding=6)
    style.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", TEXT)])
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
        self.entry = field(line, show="\u2022", width=36)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=5, padx=(0, 8))
        self.entry.bind("<Return>", lambda e: self.submit(self.entry.get()))
        button(line, "Add", lambda: self.submit(self.entry.get()), ACCENT).pack(side=tk.LEFT)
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
        self.say("Paste your key. One provider is enough; more are backups.", DIM)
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
        p, key = self.provider, key.strip()
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            self.say("Paste the whole key first.")
            return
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


class VoiceSetup(tk.Toplevel):
    """Sets the mic level from two seconds of quiet and a short read-aloud, and keeps the word list."""
    QUIET_S, MAX_READ_S = 2.0, 45

    def __init__(self, app):
        super().__init__(app, bg=BG, padx=24, pady=18)
        self.app = app
        self.title("Voice Setup")
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.stage, self.stream = "idle", None          # idle, quiet, reading, checking
        self.blocks: list = []
        tk.Label(self, text="Microphone", bg=BG, fg=TEXT, font=("Segoe UI", 10)).pack(anchor="w")
        mics, default = find_mics(refresh=app.stream is None)
        self.names = ["", *mics]
        self.mic = ttk.Combobox(self, state="readonly", font=("Segoe UI", 10),
                                values=[f"Windows default: {default or 'none'}", *mics])
        self.mic.current(self.names.index(app.settings["mic"]) if app.settings["mic"] in mics else 0)
        self.mic.bind("<<ComboboxSelected>>", lambda e: self.pick_mic())
        self.mic.pack(fill=tk.X, pady=(6, 14))
        self.head = tk.Label(self, text="Read this out loud", bg=BG, fg=TEXT, font=("Segoe UI", 13))
        self.head.pack(anchor="w")
        tk.Label(self, text=voice.PASSAGE, bg=FIELD, fg=TEXT, font=("Segoe UI", 12), wraplength=440,
                 justify=tk.LEFT, padx=14, pady=12).pack(fill=tk.X, pady=(10, 8))
        self.meter = tk.Canvas(self, height=6, bg=FIELD, highlightthickness=0)
        self.meter.pack(fill=tk.X)
        self.bar = self.meter.create_rectangle(0, 0, 0, 6, width=0, fill=ACCENT)
        self.note = tk.Label(self, bg=BG, fg=DIM, font=("Segoe UI", 9), wraplength=460, justify=tk.LEFT)
        self.note.pack(anchor="w", pady=(8, 8))
        self.go = button(self, "Start", self.press, ACCENT)
        self.go.pack(anchor="w")
        tk.Frame(self, bg=FIELD, height=1).pack(fill=tk.X, pady=14)
        tk.Label(self, text="Names or words to spell right, separated by commas", bg=BG, fg=TEXT,
                 font=("Segoe UI", 10)).pack(anchor="w")
        line = tk.Frame(self, bg=BG)
        line.pack(fill=tk.X, pady=(6, 0))
        self.words = field(line, width=40)
        self.words.insert(0, ", ".join(app.settings["words"]))
        self.words.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=5, padx=(0, 8))
        self.words.bind("<Return>", lambda e: self.close())
        button(line, "Save", self.close).pack(side=tk.LEFT)
        self.say("Press Start and stay quiet for two seconds, then read in your normal voice. "
                 "The recording goes to your provider for a check and isn't saved here.")

    def say(self, text, color=DIM):
        self.note.config(text=text, fg=color)

    def pick_mic(self):
        self.mic.selection_clear()
        self.app.settings["mic"] = self.names[self.mic.current()]
        self.save()

    def press(self):
        if self.stage == "idle":
            self.start()
        elif self.stage == "reading":
            self.finish()

    def start(self):
        if self.app.phase != "idle":
            self.say("Finish your dictation first.", RED)
            return
        self.blocks = blocks = []
        try:
            self.stream, self.using = open_mic(self.app.settings["mic"], blocks.append)
        except Exception as e:  # noqa: BLE001
            print("microphone:", e)
            self.stop_mic()
            self.say("Can't open the microphone.", RED)
            return
        self.stage = "quiet"
        self.mic.config(state=tk.DISABLED)
        self.head.config(text="Shh, stay quiet\u2026")
        self.go.config(text="Wait\u2026", state=tk.DISABLED)
        self.say(f"Listening to your room with {self.using}.")
        self.tick()

    def tick(self):
        if self.stage not in ("quiet", "reading"):
            return
        seconds = len(self.blocks) * BLOCK / SAMPLE_RATE
        level = volume(self.blocks[-1]) if self.blocks else 0.0
        self.meter.coords(self.bar, 0, 0, self.meter.winfo_width() * min(1.0, (level / 0.15) ** 0.5), 6)
        if self.stage == "quiet" and seconds >= self.QUIET_S:
            self.stage, self.split = "reading", len(self.blocks)
            self.head.config(text="Now read this out loud")
            self.go.config(text="Done", state=tk.NORMAL)
            self.say("Press Done when you finish.")
        elif self.stage == "reading" and seconds >= self.MAX_READ_S:
            self.finish()
            return
        self.after(50, self.tick)

    def stop_mic(self):
        if self.stream:
            self.stream.close()
            self.stream = None

    def finish(self):
        self.stop_mic()
        self.stage = "checking"
        self.meter.coords(self.bar, 0, 0, 0, 6)
        self.go.config(text="Checking\u2026", state=tk.DISABLED)
        blocks, self.blocks = self.blocks, []
        skip = 10                                       # opening a mic often makes a click
        result = voice.measure([volume(b) for b in blocks[skip:self.split]],
                               [volume(b) for b in blocks[self.split:]])
        if result == "silent":
            self.end(f"No sound came from {self.using}. It may be muted: check the mute button, and on a "
                     "headset swing the mic arm down. Or pick another microphone above.", RED)
            return
        if result == "noisy":
            self.end(f"Your voice wasn't much louder than the room on {self.using}. Move closer, "
                     "or pick another microphone above.", RED)
            return
        self.app.settings["min_level"], self.app.settings["noise_ratio"] = result
        self.save()
        audio = np.concatenate(blocks[self.split:])

        def work():
            try:
                score = voice.match(self.app.pool.transcribe(audio))
                if score >= 0.85:
                    text, color = f"All set. It understood {score:.0%} of the words.", GREEN
                else:
                    text, color = (f"Mic level set, but it only understood {score:.0%} of the words. "
                                   "Try again closer to the mic, reading the whole text."), RED
            except DictationError as e:
                text, color = f"Mic level set. Couldn't check the words: {e}", RED
            self.app.ui.put(lambda: self.winfo_exists() and self.end(text, color))
        threading.Thread(target=work, daemon=True).start()

    def end(self, text, color):
        self.stage = "idle"
        self.mic.config(state="readonly")
        self.head.config(text="Read this out loud")
        self.go.config(text="Try again", state=tk.NORMAL)
        self.say(text, color)

    def save(self):
        settings = self.app.settings
        settings["words"], settings["voice_done"] = voice.parse_words(self.words.get()), True
        self.app.pool.words = tuple(settings["words"])
        try:
            voice.save(settings)
        except OSError as e:
            print("saving settings failed:", e)

    def close(self):
        self.stop_mic()
        self.stage = "idle"
        self.save()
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
        button(self, "Voice setup", self.voice_setup).pack(pady=(0, 20))
        self.overlay = Overlay(self)
        self.ui: queue.Queue = queue.Queue()        # Tk may only be touched from this thread
        self.phase = "idle"                         # idle, recording, finishing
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
        self.pool = Pool(words=self.settings["words"])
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
        self.set_status(client.provider, color, note)
        if color == AMBER:
            threading.Thread(target=self._check_key, args=(client,), daemon=True).start()

    def disconnect(self, provider):
        self.pool.clients.pop(provider.id, None)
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
            self.voice_window = VoiceSetup(self)

    def _pump(self):
        while True:
            try:
                job = self.ui.get_nowait()
            except queue.Empty:
                break
            job()
        self.after(20, self._pump)

    def toggle(self):
        if self.phase == "idle":
            setup = self.voice_window
            if setup and setup.winfo_exists() and setup.stage != "idle":
                return                              # the mic is busy with Voice Setup
            self.start()
        elif self.phase == "recording":
            self.finish()

    def start(self):
        if self.hide_job:
            self.after_cancel(self.hide_job)
            self.hide_job = None
        if not self.pool.clients:
            self.overlay.set_text("")
            self.message("No API key yet. Click the API circle in the DictationStation window.")
            return
        self.overlay.set_text("")
        self.overlay.set_status("Starting\u2026", DIM)
        self.overlay.show()
        self.update_idletasks()
        session = Session(self.pool, dict(self.settings), lambda text, pending: self.ui.put(
            lambda: self.session is session and self.overlay.set_text(text, pending)))
        try:
            self.stream, _ = open_mic(self.settings["mic"], session.feed)
        except Exception as e:  # noqa: BLE001
            print("microphone:", e)
            session.cancel()
            self._stop_mic()
            self.message("Can't open the microphone.")
            return
        self.session, self.phase = session, "recording"
        self.overlay.set_status("Listening")

    def _stop_mic(self):
        if self.stream:
            self.stream.close()
            self.stream = None

    def finish(self):
        self.phase = "finishing"
        self._stop_mic()
        self.overlay.set_status("Finishing\u2026", DIM)
        threading.Thread(target=self._deliver, args=(self.session,), daemon=True).start()

    def _deliver(self, session):
        note = None
        try:
            text, clean = session.finish()
            if session.cancelled:
                return
            if not text:
                note = "Nothing to insert." if session.lines else "I didn't hear anything. Is your mic muted?"
            elif clean:
                self.ui.put(self.overlay.hide)
                paste(text)
            else:
                write_clipboard(text)
                note = "Clean-up failed. Your raw words are on the clipboard."
        except Exception as e:  # noqa: BLE001
            print("dictation failed:", repr(e))
            note = str(e) if isinstance(e, DictationError) else "Something went wrong. See app.log."
        self.ui.put(lambda: self._end(session, note))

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

    def message(self, text):
        self.overlay.set_status(text, RED)
        self.overlay.show()
        self.hide_job = self.after(3500, self.overlay.hide)

    def close(self):
        self._stop_mic()
        self.destroy()


def main():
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
