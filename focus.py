"""Tells whether a text box is selected, by asking Windows' accessibility service."""
import ctypes
import queue
import threading
import uuid
from ctypes import wintypes

user32 = ctypes.WinDLL("user32")
ole32 = ctypes.WinDLL("ole32")
oleaut32 = ctypes.WinDLL("oleaut32")

VALUE_READ_ONLY, CONTROL_TYPE, HAS_VALUE = 30046, 30003, 30043
EDIT, DOCUMENT = 50004, 50030
# Button, calendar, check box, link, image, list item, list, menu, menu bar, menu item, progress bar, radio button,
# scroll bar, slider, status bar, tab, tab item, tool bar, tool tip, tree, tree item, thumb, split button, title bar
NOT_TEXT = {50000, 50001, 50002, 50005, 50006, 50007, 50008, 50009, 50010, 50011, 50012, 50013, 50014, 50015,
            50017, 50018, 50019, 50021, 50022, 50023, 50024, 50027, 50031, 50037}
DESKTOP = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]


class VARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("pad", ctypes.c_ushort * 3), ("value", ctypes.c_longlong),
                ("more", ctypes.c_void_p)]


user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
user32.GetGUIThreadInfo.restype = wintypes.BOOL
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                   ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
ole32.CoCreateInstance.restype = ctypes.c_long
oleaut32.VariantClear.argtypes = [ctypes.POINTER(VARIANT)]
oleaut32.VariantClear.restype = ctypes.c_long


def _guid(text):
    return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


_CLSID_UIA = _guid("ff48dba4-60ef-4201-aa87-54103eef594e")
_IID_UIA = _guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee")


def _call(obj, index, *args):
    """Call a COM method by its place in the interface."""
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *(type(a) for a in args))(table[index])(obj, *args)


def _property(element, number):
    var = VARIANT()
    if _call(element, 10, ctypes.c_int(number), ctypes.pointer(var)):      # GetCurrentPropertyValue
        return None
    if var.vt == 3:                                 # a number
        return ctypes.c_int(var.value & 0xFFFFFFFF).value
    if var.vt == 11:                                # yes or no
        return bool(var.value & 0xFFFF)
    oleaut32.VariantClear(ctypes.byref(var))
    return None


class _UIAWorker:
    """Persistent COM/UIAutomation worker thread, replaced only if a frozen app hangs it."""

    def __init__(self):
        self._req: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        hr = ole32.CoInitializeEx(None, 0)
        service = ctypes.c_void_p()
        try:
            if ole32.CoCreateInstance(_CLSID_UIA, None, 1, _IID_UIA, ctypes.byref(service)):
                service = ctypes.c_void_p()
            while True:
                reply = self._req.get()
                if reply is None:
                    break
                result = None
                if service:
                    element = ctypes.c_void_p()
                    try:
                        if not _call(service, 8, ctypes.pointer(element)) and element:  # GetFocusedElement
                            result = tuple(_property(element, n)
                                           for n in (CONTROL_TYPE, HAS_VALUE, VALUE_READ_ONLY))
                    finally:
                        if element:
                            _call(element, 2)       # Release
                reply.put(result)
        finally:
            if service:
                _call(service, 2)                   # Release
            if hr >= 0:
                ole32.CoUninitialize()

    def query(self, timeout: float = 1.0):
        reply: queue.Queue = queue.Queue(maxsize=1)
        self._req.put(reply)
        return reply.get(timeout=timeout)


_worker_lock = threading.Lock()
_worker: _UIAWorker | None = None


def _focused():
    """(control type, has a value, is read-only) of the selected element, or None."""
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = _UIAWorker()
        worker = _worker
    try:
        return worker.query(1.0)
    except queue.Empty:
        # A frozen app hung UIA; abandon this worker and spin up a fresh one next time.
        with _worker_lock:
            if _worker is worker:
                _worker = None
        return None


def _judge(kind, has_value, read_only):
    if kind in NOT_TEXT:
        return False
    if has_value and not read_only:
        return True
    if kind == EDIT:
        return not read_only
    if kind == DOCUMENT and has_value:              # a web page with nothing selected
        return False
    return None


def text_box_selected() -> bool | None:
    """True, False, or None if Windows can't tell."""
    window = user32.GetForegroundWindow()
    if not window:
        return False
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    thread = user32.GetWindowThreadProcessId(wintypes.HWND(window), None)
    if user32.GetGUIThreadInfo(thread, ctypes.byref(info)) and info.hwndCaret:
        return True
    name = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(window, name, 64)
    if name.value in DESKTOP:
        return False
    found = _focused()
    return _judge(*found) if found else None
