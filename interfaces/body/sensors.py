"""
interfaces/body/sensors.py

What FRIDAY's body senses: where the cursor is, how long since any input, whether something is
fullscreen (a game, a video — she hides), and how much you're typing and scrolling.

Input comes from low-level Windows hooks on their own thread. The body counts typing and scrolling.
An optional observer receives a correction flag and mouse measurements for immediate aggregation.
"""

import ctypes
import threading
import time
from ctypes import wintypes
from typing import Protocol

from core.logger import logger

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_KEYDOWN, WM_SYSKEYDOWN, WM_MOUSEWHEEL, WM_MOUSEHWHEEL, WM_QUIT = 0x0100, 0x0104, 0x020A, 0x020E, 0x0012
WM_MOUSEMOVE = 0x0200
BUTTON_DOWN = (0x0201, 0x0204, 0x0207, 0x020B)
VK_BACK, VK_DELETE = 0x08, 0x2E
WHEEL_DELTA = 120
LLKHF_INJECTED, LLMHF_INJECTED = 0x10, 0x01
QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE = 2, 3, 4

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.PeekMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class InputObserver(Protocol):
    def key(self, correction: bool) -> None: ...
    def move(self, x: int, y: int) -> None: ...
    def click(self) -> None: ...
    def scroll(self, notches: float) -> None: ...


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def cursor() -> tuple[int, int]:
    p = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def idle_seconds() -> float:
    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    return ((kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0


def fullscreen() -> bool:
    """A fullscreen game, video or presentation is in front: she gets out of the way."""
    state = ctypes.c_int()
    try:
        return ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0 and state.value in (
            QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE)
    except OSError:
        return False


def work_area() -> tuple[int, int, int, int]:
    """The screen minus the taskbar: (left, top, right, bottom)."""
    rect = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return rect.left, rect.top, rect.right, rect.bottom


class InputCounter:
    """Counts key presses and scroll-wheel notches, system-wide, on its own thread."""

    def __init__(self, observer: InputObserver | None = None):
        self.keys = 0
        self.wheel = 0
        self.last_key = 0.0  # time.monotonic() of the last key press (conversation mode: typing ≠ silence)
        self._observer = observer
        self._closing = threading.Event()
        self._ready = threading.Event()
        self._failed = threading.Event()
        self._thread_id = None
        self._procs = (HOOKPROC(self._keyboard), HOOKPROC(self._mouse))  # kept alive
        self._thread = threading.Thread(target=self._run, name="friday-body-input", daemon=True)

    def start(self) -> None:
        self._thread.start()

    @property
    def running(self) -> bool:
        return self._ready.is_set() and not (self._closing.is_set() or self._failed.is_set())

    def stop(self, timeout: float) -> None:
        self._closing.set()
        if self._thread_id is not None:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread.is_alive():
            self._thread.join(timeout)

    def take(self) -> tuple[int, int]:
        """(keys, wheel) since the last call."""
        keys, wheel = self.keys, self.wheel
        self.keys -= keys
        self.wheel -= wheel
        return keys, wheel

    def _keyboard(self, code, wparam, lparam):
        try:
            if code >= 0 and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                data = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not data.flags & LLKHF_INJECTED:
                    if self._observer is None:
                        self.keys += 1
                        self.last_key = time.monotonic()
                    elif self.running:
                        self._observer.key(data.vkCode in (VK_BACK, VK_DELETE))
        except Exception:
            self._failed.set()
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _mouse(self, code, wparam, lparam):
        try:
            if code >= 0:
                wheel = wparam in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL)
                if self._observer is None and wheel:
                    self.wheel += 1
                elif self._observer is not None and self.running:
                    data = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if not data.flags & LLMHF_INJECTED:
                        if wparam == WM_MOUSEMOVE:
                            self._observer.move(data.pt.x, data.pt.y)
                        elif wparam in BUTTON_DOWN:
                            self._observer.click()
                        elif wheel:
                            self._observer.scroll(abs(ctypes.c_short(data.mouseData >> 16).value) / WHEEL_DELTA)
        except Exception:
            self._failed.set()
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _run(self) -> None:
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._thread_id = kernel32.GetCurrentThreadId()
        hooks = []
        try:
            for hook, proc in zip((WH_KEYBOARD_LL, WH_MOUSE_LL), self._procs, strict=True):
                if self._closing.is_set():
                    return
                hooks.append(user32.SetWindowsHookExW(hook, proc, None, 0))
            if not all(hooks):
                logger.warning('Windows refused an input hook.')
                if self._observer is not None:
                    return
            self._ready.set()
            while not self._closing.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._ready.clear()
            for hook in hooks:
                if hook:
                    user32.UnhookWindowsHookEx(hook)
            self._thread_id = None
