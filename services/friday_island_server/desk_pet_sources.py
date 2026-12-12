"""Title-free local Windows display notifications and system measurements."""
import ctypes
import logging
import math
import os
import threading
from ctypes import wintypes as W
from dataclasses import dataclass
from uuid import UUID

import psutil

from core.alive_events import PetDisplay
from services.briefing_context import input_idle_seconds

logger = logging.getLogger(__name__)
SESSION_DISPLAY = UUID('2b84c20e-ad23-4ddf-93db-05ffbd7efca5').bytes_le
PBT_POWERSETTINGCHANGE = 0x8013
WM_WTSSESSION_CHANGE = 0x02B1
WTS_LOCK, WTS_UNLOCK = 7, 8
DISPLAY_VALUES = {0: 'off', 1: 'on', 2: 'dim'}
ENDPOINT_FORM_FACTOR = '{1DA5D803-D492-4EDD-8C23-E0C0FFEE7F0E}'


class PowerSetting(ctypes.Structure):
    _fields_ = [('guid', ctypes.c_ubyte * 16), ('length', ctypes.c_uint32), ('value', ctypes.c_uint32)]


class PowerStatus(ctypes.Structure):
    _fields_ = [('ac', W.BYTE), ('flags', W.BYTE), ('percent', W.BYTE), ('saver', W.BYTE),
                ('remaining', W.DWORD), ('full_time', W.DWORD)]


def display_value(setting: PowerSetting) -> PetDisplay | None:
    if bytes(setting.guid) == SESSION_DISPLAY and setting.length == ctypes.sizeof(ctypes.c_uint32):
        return DISPLAY_VALUES.get(setting.value)
    return None


def _locked(user) -> bool:
    user.OpenInputDesktop.argtypes = (W.DWORD, W.BOOL, W.DWORD)
    user.OpenInputDesktop.restype = W.HANDLE
    user.GetUserObjectInformationW.argtypes = (W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD, ctypes.POINTER(W.DWORD))
    user.CloseDesktop.argtypes = (W.HANDLE,)
    desktop = user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
    if not desktop:
        return True
    try:
        name, size = ctypes.create_unicode_buffer(128), W.DWORD()
        return not user.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(size)) or name.value != 'Default'
    finally:
        user.CloseDesktop(desktop)


class DisplayMonitor:
    def __init__(self):
        self.display: PetDisplay = 'unknown'
        self.locked = os.name == 'nt'
        self.unlocked = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._hwnd = None

    def start(self):
        if os.name != 'nt' or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._listen, name='friday-desk-pet-display', daemon=True)
        self._thread.start()

    def snapshot(self) -> tuple[PetDisplay, int]:
        with self._lock:
            return ('locked' if self.locked else self.display), self.unlocked

    def _listen(self):
        import win32api
        import win32con
        import win32gui
        import win32ts

        user = ctypes.WinDLL('user32', use_last_error=True)
        with self._lock:
            self.locked = _locked(user)
        instance = win32api.GetModuleHandle(None)
        kind = f'FridayDeskPetDisplay{threading.get_ident()}'
        registration, session, registered = None, False, False
        user.RegisterPowerSettingNotification.argtypes = (W.HANDLE, ctypes.c_void_p, W.DWORD)
        user.RegisterPowerSettingNotification.restype = W.HANDLE
        user.UnregisterPowerSettingNotification.argtypes = (W.HANDLE,)

        def message(hwnd, code, wparam, lparam):
            if code == win32con.WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE and lparam:
                state = display_value(PowerSetting.from_address(lparam))
                if state is not None:
                    with self._lock:
                        self.display = state
                return 1
            if code == WM_WTSSESSION_CHANGE and wparam in {WTS_LOCK, WTS_UNLOCK}:
                with self._lock:
                    self.locked = wparam == WTS_LOCK
                    self.unlocked += int(wparam == WTS_UNLOCK)
                return 0
            if code == win32con.WM_CLOSE:
                win32gui.PostQuitMessage(0)
                return 0
            return win32gui.DefWindowProc(hwnd, code, wparam, lparam)

        try:
            window = win32gui.WNDCLASS()
            window.hInstance, window.lpszClassName, window.lpfnWndProc = instance, kind, message
            win32gui.RegisterClass(window)
            registered = True
            hwnd = self._hwnd = win32gui.CreateWindowEx(0, kind, '', 0, 0, 0, 0, 0, 0, 0, instance, None)
            guid = (ctypes.c_ubyte * len(SESSION_DISPLAY)).from_buffer_copy(SESSION_DISPLAY)
            registration = user.RegisterPowerSettingNotification(hwnd, guid, 0)
            if not registration:
                logger.info('Desk pet display power notifications are unavailable.')
            try:
                win32ts.WTSRegisterSessionNotification(hwnd, win32ts.NOTIFY_FOR_THIS_SESSION)
                session = True
            except win32ts.error:
                logger.info('Desk pet session notifications are unavailable.')
            if not self._stop.is_set():
                win32gui.PumpMessages()
        except (OSError, win32gui.error) as error:
            logger.warning('Desk pet display monitor unavailable (%s)', type(error).__name__)
        finally:
            if registration:
                user.UnregisterPowerSettingNotification(registration)
            if self._hwnd:
                if session:
                    win32ts.WTSUnRegisterSessionNotification(self._hwnd)
                win32gui.DestroyWindow(self._hwnd)
                self._hwnd = None
            if registered:
                win32gui.UnregisterClass(kind, instance)

    def close(self):
        self._stop.set()
        if self._hwnd:
            import win32gui

            if win32gui.IsWindow(self._hwnd):
                win32gui.PostMessage(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
        if self._thread is not None:
            self._thread.join()
            self._thread = None


def _battery():
    if os.name == 'nt':
        status = PowerStatus()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)) and status.percent <= 100 and status.flags != 128:
            return float(status.percent), {0: False, 1: True}.get(status.ac), bool(status.flags & 8) if status.flags != 255 else None
        return None, None, None
    value = psutil.sensors_battery()
    return (value.percent, value.power_plugged, None) if value is not None else (None, None, None)


def hardware() -> tuple[float | None, bool | None]:
    """Read actual CPU thermometers when exposed and the default output's form factor."""
    if os.name != 'nt':
        sensors = getattr(psutil, 'sensors_temperatures', lambda: {})()
        return max((row.current for name in ('coretemp', 'k10temp', 'zenpower', 'cpu_thermal')
                    for row in sensors.get(name, ()) if math.isfinite(row.current)), default=None), None
    import pythoncom
    from comtypes import COMError, GUID
    from pycaw.api.mmdeviceapi.depend.structures import PROPERTYKEY
    from pycaw.constants import EDataFlow, ERole, STGM
    from pycaw.utils import AudioUtilities
    from win32com.client import GetObject

    pythoncom.CoInitialize()
    try:
        temperature, headphones = None, None
        for name in ('LibreHardwareMonitor', 'OpenHardwareMonitor'):
            try:
                monitor = GetObject(r'winmgmts:\\.\root' + '\\' + name)
                entries = monitor.ExecQuery("SELECT Identifier, Value FROM Sensor WHERE SensorType = 'Temperature'")
                cpu = [float(row.Value) for row in entries if row.Value is not None and
                       str(row.Identifier).casefold().split('/')[1:2] in (['intelcpu'], ['amdcpu'])]
                temperature = max((t for t in cpu if 0 <= t <= 150), default=None)
                if temperature is not None:
                    break
            except (pythoncom.com_error, OSError, ValueError, TypeError):
                continue
        try:
            devices = AudioUtilities.GetDeviceEnumerator()
            device = devices.GetDefaultAudioEndpoint(EDataFlow.eRender.value, ERole.eMultimedia.value) if devices else None
            if device is not None:
                store = device.OpenPropertyStore(STGM.STGM_READ.value)
                value = store.GetValue(PROPERTYKEY(GUID(ENDPOINT_FORM_FACTOR), 0))
                try:
                    factor = value.GetValue()
                    headphones = factor in {3, 5} if type(factor) is int else None
                finally:
                    value.clear()
        except (COMError, OSError, AttributeError, RuntimeError):
            pass
        return temperature, headphones
    finally:
        pythoncom.CoUninitialize()


@dataclass(frozen=True)
class SystemReading:
    idle_seconds: float | None = None
    cpu_percent: float | None = None
    ram_percent: float | None = None
    battery_percent: float | None = None
    plugged: bool | None = None
    charging: bool | None = None
    temperature_c: float | None = None
    headphones: bool | None = None


class SystemMonitor:
    def __init__(self):
        self.previous_cpu: tuple[float, float] | None = None

    def sample(self) -> SystemReading:
        times = psutil.cpu_times()
        current = (sum(times) - getattr(times, 'guest', 0) - getattr(times, 'guest_nice', 0),
                   times.idle + getattr(times, 'iowait', 0))
        previous, self.previous_cpu = self.previous_cpu, current
        cpu = None
        if previous and current[0] > previous[0]:
            cpu = min(100., max(0., 100 * (1 - (current[1] - previous[1]) / (current[0] - previous[0]))))
        battery, plugged, charging = _battery()
        return SystemReading(input_idle_seconds(), cpu, psutil.virtual_memory().percent, battery, plugged, charging)


def cursor() -> tuple[int, int] | None:
    if os.name == 'nt':
        point = W.POINT()
        if ctypes.windll.user32.GetPhysicalCursorPos(ctypes.byref(point)):
            return point.x, point.y
    return None
