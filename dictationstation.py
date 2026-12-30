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

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if sys.stdout is None or sys.stderr is None:        # started with pythonw: no console
    _log = open(os.path.join(APP_DIR, "app.log"), "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

import numpy as np
import sounddevice as sd
import win32clipboard
import win32con

from providers import (PROVIDERS, SAMPLE_RATE, Client, DictationError, Pool, clean_segment, delete_key,
                       load_key, opencode_key, save_key, saved_key)

BLOCK = SAMPLE_RATE * 30 // 1000        # 30 ms of audio
SEGMENT_PAUSE_S = 0.6                   # a pause this long sends what was said so far
MAX_SEGMENT_S = 25
MIN_SPEECH_S = 0.15
MIN_LEVEL = 0.012                       # quietest volume that counts as speech; lower it for a quiet mic
NOISE_RATIO = 3.0                       # speech must be this many times louder than the room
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


class Session:
    """One dictation. feed() takes audio; finish() returns (text, cleaned_up)."""

    def __init__(self, pool, on_text=lambda text, pending: None):
        self.pool, self.on_text = pool, on_text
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
        noise, buf, speech_s, quiet_s = 0.004, [], 0.0, 0.0
        while (block := self._block_q.get()) is not None:
            level = float(np.sqrt(np.mean(block ** 2)))
            loud = level > max(MIN_LEVEL, noise * NOISE_RATIO)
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
GREEN, AMBER, GREY = "#3f8f5f", "#b07d2b", "#5a5651"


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


class KeySetup(tk.Toplevel):
    """The Setup API Keys window: one row per provider. A key is tested before it is saved."""

    def __init__(self, app):
        super().__init__(app, bg=BG, padx=24, pady=18)
        self.app = app
        self.title("Setup API Keys")
        self.resizable(False, False)
        tk.Label(self, text="Connect one or more providers", bg=BG, fg=TEXT,
                 font=("Segoe UI", 13)).pack(anchor="w")
        tk.Label(self, text="Groq or Gemini alone is enough. With more than one, the others are backups.\n"
                            "Keys are stored in Windows Credential Manager on this PC.",
                 bg=BG, fg=DIM, font=("Segoe UI", 9), justify=tk.LEFT).pack(anchor="w", pady=(4, 6))
        self.rows = {p.id: self._row(p) for p in PROVIDERS}
        self.refresh()

    def _row(self, p):
        box = tk.Frame(self, bg=BG)
        box.pack(fill=tk.X, pady=(12, 0))
        top = tk.Frame(box, bg=BG)
        top.pack(fill=tk.X)
        dot = tk.Label(top, text="\u25cf", bg=BG, font=("Segoe UI", 12))
        dot.pack(side=tk.LEFT)
        tk.Label(top, text=p.name, bg=BG, fg=TEXT, font=("Segoe UI", 11, "bold")).pack(side=tk.LEFT, padx=(4, 8))
        tk.Label(top, text=p.does, bg=BG, fg=DIM, font=("Segoe UI", 9)).pack(side=tk.LEFT)
        line = tk.Frame(box, bg=BG)
        line.pack(fill=tk.X, pady=4)
        entry = tk.Entry(line, show="\u2022", width=34, font=("Segoe UI", 11))
        entry.pack(side=tk.LEFT, padx=(0, 8), ipady=3)
        entry.bind("<Return>", lambda e: self.submit(p, entry.get()))
        button(line, "Test and save", lambda: self.submit(p, entry.get()), ACCENT).pack(side=tk.LEFT)
        button(line, "Get a key", lambda: webbrowser.open(p.key_page)).pack(side=tk.LEFT, padx=8)
        found = opencode_key(p)
        if found:
            button(line, "Use OpenCode's key", lambda: self.submit(p, found)).pack(side=tk.LEFT, padx=(0, 8))
        remove = button(line, "Remove", lambda: self.remove(p))
        remove.pack(side=tk.LEFT)
        note = tk.Label(box, bg=BG, fg=DIM, font=("Segoe UI", 9))
        note.pack(anchor="w")
        return {"dot": dot, "entry": entry, "note": note, "remove": remove}

    def refresh(self):
        for p in PROVIDERS:
            row, (color, note) = self.rows[p.id], self.app.status.get(p.id, (GREY, "Not connected"))
            row["dot"].config(fg=color)
            row["note"].config(text=note, fg=RED if color == RED else DIM)
            row["remove"].config(state=tk.NORMAL if saved_key(p) else tk.DISABLED)

    def say(self, p, text, color=RED):
        self.rows[p.id]["note"].config(text=text, fg=color)

    def submit(self, p, key):
        key = key.strip()
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            self.say(p, "Paste the whole key first.")
            return
        self.say(p, "Testing\u2026", DIM)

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
            self.app.ui.put(lambda: self.done(p, client, error))
        threading.Thread(target=work, daemon=True).start()

    def done(self, p, client, error):
        if not error:
            self.app.connect(client, GREEN, "Connected")
        if self.winfo_exists():
            if error:
                self.say(p, error)
            else:
                self.rows[p.id]["entry"].delete(0, tk.END)

    def remove(self, p):
        delete_key(p)
        self.app.disconnect(p)


class DictationStation(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("DictationStation")
        self.configure(bg=BG)
        self.resizable(False, False)
        icon = os.path.join(APP_DIR, "icon.ico")
        if os.path.exists(icon):
            self.iconbitmap(icon)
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
        self.api_note.pack(pady=(2, 18))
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
        self.pool = Pool()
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
        elif not self.pool.has_speech:
            color, note = AMBER, "Add Groq or Gemini for speech. Click to set up."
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
        session = Session(self.pool, lambda text, pending: self.ui.put(
            lambda: self.session is session and self.overlay.set_text(text, pending)))
        try:
            self.stream = sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=BLOCK,
                callback=lambda data, *_: session.feed(data[:, 0].copy()))
            self.stream.start()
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
                note = "Nothing to insert." if session.lines else "I didn't hear anything."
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
