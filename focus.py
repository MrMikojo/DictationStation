"""Tells whether a text box is selected, by asking Windows' accessibility service."""
import ctypes
import threading
import uuid
from ctypes import wintypes

user32 = ctypes.WinDLL("user32")
ole32 = ctypes.WinDLL("ole32")
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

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


def _guid(text):
    return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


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
    ctypes.WinDLL("oleaut32").VariantClear(ctypes.byref(var))
    return None


def _focused():
    """(control type, has a value, is read-only) of the selected element, or None."""
    ole32.CoInitializeEx(None, 0)
    service, element = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        if ole32.CoCreateInstance(_guid("ff48dba4-60ef-4201-aa87-54103eef594e"), None, 1,
                                  _guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"), ctypes.byref(service)):
            return None
        if _call(service, 8, ctypes.pointer(element)) or not element:           # GetFocusedElement
            return None
        return tuple(_property(element, n) for n in (CONTROL_TYPE, HAS_VALUE, VALUE_READ_ONLY))
    finally:
        for obj in (element, service):
            if obj:
                _call(obj, 2)                       # Release
        ole32.CoUninitialize()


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
    found = []
    ask = threading.Thread(target=lambda: found.append(_focused()), daemon=True)
    ask.start()
    ask.join(1.0)                                   # a frozen app may never answer
    return _judge(*found[0]) if found and found[0] else None
