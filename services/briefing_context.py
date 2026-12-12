"""Read-only input/fullscreen/battery metadata; never window text or screenshots."""
import ctypes
from ctypes import wintypes as W
import os


class LastInput(ctypes.Structure):
    _fields_ = [('cbSize', W.UINT), ('dwTime', W.DWORD)]


class Monitor(ctypes.Structure):
    _fields_ = [('cbSize', W.DWORD), ('screen', W.RECT), ('work', W.RECT), ('flags', W.DWORD)]


def input_idle_seconds(user=None, kernel=None):
    if os.name != 'nt':
        return None
    user = user if user is not None else ctypes.windll.user32
    kernel = kernel if kernel is not None else ctypes.windll.kernel32
    info = LastInput(ctypes.sizeof(LastInput), 0)
    return ((kernel.GetTickCount() - info.dwTime) & 0xffffffff) / 1000 if user.GetLastInputInfo(ctypes.byref(info)) else None


def desktop(*, include_idle=False):
    unknown = dict(active=False, fullscreen=None)
    if include_idle:
        unknown['idle_seconds'] = None
    if os.name != 'nt':
        return unknown
    try:
        user, kernel = ctypes.WinDLL('user32'), ctypes.WinDLL('kernel32')
        signatures = {
            'GetForegroundWindow': ([], W.HWND), 'GetShellWindow': ([], W.HWND), 'GetDesktopWindow': ([], W.HWND),
            'IsIconic': ([W.HWND], W.BOOL), 'GetWindowRect': ([W.HWND, ctypes.POINTER(W.RECT)], W.BOOL),
            'MonitorFromWindow': ([W.HWND, W.DWORD], W.HANDLE),
            'GetMonitorInfoW': ([W.HANDLE, ctypes.POINTER(Monitor)], W.BOOL),
            'GetClassNameW': ([W.HWND, W.LPWSTR, ctypes.c_int], ctypes.c_int),
            'GetLastInputInfo': ([ctypes.POINTER(LastInput)], W.BOOL),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(user, name)
            fn.argtypes, fn.restype = args, result
        idle = input_idle_seconds(user, kernel)
        state = dict(active=idle is not None and idle <= 30, fullscreen=None)
        if include_idle:
            state['idle_seconds'] = idle
        hwnd = user.GetForegroundWindow()
        if not hwnd:
            return state
        name = ctypes.create_unicode_buffer(128)
        user.GetClassNameW(hwnd, name, 128)
        if hwnd in {user.GetShellWindow(), user.GetDesktopWindow()} or name.value in {
                'Progman', 'WorkerW', 'Shell_TrayWnd', 'Shell_SecondaryTrayWnd'} or user.IsIconic(hwnd):
            return dict(state, fullscreen=False)
        user.SetThreadDpiAwarenessContext.argtypes, user.SetThreadDpiAwarenessContext.restype = [W.HANDLE], W.HANDLE
        previous = user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        try:
            rect, monitor = W.RECT(), Monitor()
            monitor.cbSize = ctypes.sizeof(Monitor)
            if not user.GetWindowRect(hwnd, ctypes.byref(rect)) or not user.GetMonitorInfoW(
                    user.MonitorFromWindow(hwnd, 2), ctypes.byref(monitor)):
                return state
            screen = monitor.screen
            fullscreen = rect.left <= screen.left and rect.top <= screen.top and rect.right >= screen.right and rect.bottom >= screen.bottom
            return dict(state, fullscreen=fullscreen)
        finally:
            if previous:
                user.SetThreadDpiAwarenessContext(previous)
    except (OSError, AttributeError):
        return unknown


def battery():
    try:
        import psutil
        value = psutil.sensors_battery()
        return dict(percent=value.percent, plugged=value.power_plugged, charging=value.power_plugged) if value else None
    except (OSError, RuntimeError, ImportError):
        return None
