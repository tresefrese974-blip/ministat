# -*- coding: utf-8 -*-
"""MiniStat — компактный прозрачный монитор системы поверх окон Windows.

Показывает температуру и загрузку видеокарты, видеопамять, процессор,
оперативную память, мощность и обороты кулера. Окно не имеет рамки,
не показывается в панели задач, не забирает фокус у игры и может
пропускать клики сквозь себя.

Запуск:  pythonw overlay.py
Проверка источников:  python overlay.py --check
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import struct
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque

VERSION = "2.0"
APP_TITLE = "MiniStat"

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
LOG_PATH = os.path.join(BASE, "overlay.log")

KEY_COLOR = "#010101"
PANEL_BG = "#0C1117"
PANEL_EDGE = "#242D39"
TXT = "#E6EDF3"
MUTED = "#7D8896"
DIM = "#4E5866"
ACCENT = "#4C9EFF"
GOOD = "#3FB950"
WARN = "#D29922"
BAD = "#F85149"

DEFAULT_CONFIG = {
    "x": None,
    "y": None,
    "alpha": 0.9,
    "scale": 1.0,
    "locked": False,
    "compact": False,
    "hint_shown": False,
    "rows": {"gpu": True, "vram": True, "cpu": True, "ram": True, "power": True},
}


def log_error():
    """Складывает traceback в overlay.log рядом со скриптом."""
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S]\n"))
            f.write(traceback.format_exc())
            f.write("\n")
    except Exception:
        pass


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key, value in data.items():
                if key == "rows" and isinstance(value, dict):
                    cfg["rows"].update({k: bool(v) for k, v in value.items() if k in cfg["rows"]})
                elif key in cfg:
                    cfg[key] = value
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        log_error()


# --------------------------------------------------------------- Windows API

pdh = ctypes.WinDLL("pdh.dll")
k32 = ctypes.WinDLL("kernel32.dll")
u32 = ctypes.WinDLL("user32.dll")
gdi = ctypes.WinDLL("gdi32.dll")


class _FmtValue(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class _CounterItem(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _FmtValue)]


pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wt.HANDLE)]
pdh.PdhOpenQueryW.restype = wt.LONG
pdh.PdhAddEnglishCounterW.argtypes = [wt.HANDLE, wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wt.HANDLE)]
pdh.PdhAddEnglishCounterW.restype = wt.LONG
pdh.PdhCollectQueryData.argtypes = [wt.HANDLE]
pdh.PdhCollectQueryData.restype = wt.LONG
pdh.PdhGetFormattedCounterArrayW.argtypes = [
    wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD), ctypes.c_void_p
]
pdh.PdhGetFormattedCounterArrayW.restype = wt.LONG

PDH_FMT_DOUBLE_NOCAP = 0x00000200 | 0x00008000


class Pdh:
    """Счётчики производительности Windows: загрузка GPU и занятая видеопамять."""

    def __init__(self):
        self.query = wt.HANDLE()
        self.ok = pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query)) == 0
        self._counters = {}

    def _counter(self, path):
        if path not in self._counters:
            handle = wt.HANDLE()
            rc = pdh.PdhAddEnglishCounterW(self.query, path, 0, ctypes.byref(handle))
            self._counters[path] = handle if rc == 0 else None
        return self._counters[path]

    def collect(self):
        return self.ok and pdh.PdhCollectQueryData(self.query) == 0

    def values(self, path):
        """Список (имя_экземпляра, значение) по wildcard-пути счётчика."""
        counter = self._counter(path)
        if not counter:
            return []
        size = wt.DWORD(0)
        count = wt.DWORD(0)
        pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE_NOCAP,
                                         ctypes.byref(size), ctypes.byref(count), None)
        if size.value == 0:
            return []
        buf = ctypes.create_string_buffer(size.value)
        rc = pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE_NOCAP,
                                              ctypes.byref(size), ctypes.byref(count), buf)
        if rc != 0:
            return []
        items = ctypes.cast(buf, ctypes.POINTER(_CounterItem))
        out = []
        for i in range(count.value):
            item = items[i]
            if item.FmtValue.CStatus in (0, 1):
                out.append((item.szName or "", item.FmtValue.doubleValue))
        return out


class _MemStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _ProcEntry(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
                ("szExeFile", ctypes.c_char * 260)]


def _filetime_value(ft):
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _system_times():
    idle, kernel, user = wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
    k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    return _filetime_value(idle), _filetime_value(kernel) + _filetime_value(user)


def memory_info():
    """(всего, занято) оперативной памяти в байтах."""
    mem = _MemStatus()
    mem.dwLength = ctypes.sizeof(_MemStatus)
    k32.GlobalMemoryStatusEx(ctypes.byref(mem))
    return mem.ullTotalPhys, mem.ullTotalPhys - mem.ullAvailPhys


def process_running(name_part):
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap == wt.HANDLE(-1).value:
        return False
    entry = _ProcEntry()
    entry.dwSize = ctypes.sizeof(_ProcEntry)
    found = False
    try:
        ok = k32.Process32First(snap, ctypes.byref(entry))
        while ok:
            if name_part.lower() in entry.szExeFile.decode("mbcs", "ignore").lower():
                found = True
                break
            ok = k32.Process32Next(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return found


# ---------------------------------------------------------------------- DXGI

class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]


class _DXGI_ADAPTER_DESC(ctypes.Structure):
    _fields_ = [
        ("Description", wt.WCHAR * 128), ("VendorId", wt.UINT), ("DeviceId", wt.UINT),
        ("SubSysId", wt.UINT), ("Revision", wt.UINT),
        ("DedicatedVideoMemory", ctypes.c_size_t), ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t), ("AdapterLuid", _LUID),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


_ADAPTER_CACHE = None


def adapter_info():
    """Имя дискретного видеоадаптера и объём его памяти через DXGI.

    На ноутбуках с двумя видеокартами возвращает карту с наибольшим объёмом
    собственной видеопамяти, чтобы VRAM и температура относились к одной GPU.
    """
    global _ADAPTER_CACHE
    if _ADAPTER_CACHE is not None:
        return _ADAPTER_CACHE
    best = {"name": "", "dedicated": 0, "shared": 0}
    try:
        dxgi = ctypes.WinDLL("dxgi")
        iid = _GUID(0x770AAE78, 0xF26F, 0x4DBA,
                    (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87))
        factory = ctypes.c_void_p()
        if dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) != 0:
            return best
        vtable = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        enum_adapters = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wt.UINT,
                                           ctypes.POINTER(ctypes.c_void_p))(vtable[12])
        release_factory = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])

        for index in range(8):
            adapter = ctypes.c_void_p()
            if enum_adapters(factory, index, ctypes.byref(adapter)) != 0 or not adapter:
                break
            avtable = ctypes.cast(adapter, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            get_desc = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                                          ctypes.POINTER(_DXGI_ADAPTER_DESC))(avtable[8])
            desc = _DXGI_ADAPTER_DESC()
            if get_desc(adapter, ctypes.byref(desc)) == 0:
                dedicated = int(desc.DedicatedVideoMemory)
                if dedicated > best["dedicated"] or not best["name"]:
                    best = {"name": desc.Description, "dedicated": dedicated,
                            "shared": int(desc.SharedSystemMemory)}
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(avtable[2])(adapter)

        release_factory(factory)
    except Exception:
        log_error()
    _ADAPTER_CACHE = best
    return best


# ------------------------------------------------------------ разделяемая память

k32.OpenFileMappingW.restype = wt.HANDLE
k32.OpenFileMappingW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
k32.MapViewOfFile.restype = ctypes.c_void_p
k32.MapViewOfFile.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t]
k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]


class _SharedSection:
    def __init__(self, name):
        self.name = name
        self.handle = None
        self.view = None

    def open(self):
        if self.view:
            return True
        self.handle = k32.OpenFileMappingW(0x0004, False, self.name)
        if not self.handle:
            return False
        self.view = k32.MapViewOfFile(self.handle, 0x0004, 0, 0, 0)
        if not self.view:
            k32.CloseHandle(self.handle)
            self.handle = None
            return False
        return True

    def raw(self, offset, size):
        buf = ctypes.create_string_buffer(size)
        ctypes.memmove(buf, self.view + offset, size)
        return buf.raw

    def dwords(self, offset, count):
        return list(ctypes.cast(self.view + offset, ctypes.POINTER(wt.DWORD))[0:count])

    def close(self):
        if self.view:
            k32.UnmapViewOfFile(self.view)
            self.view = None
        if self.handle:
            k32.CloseHandle(self.handle)
            self.handle = None


def _text(raw):
    return raw.split(b"\0")[0].decode("mbcs", "ignore").strip()


# ------------------------------------------------------------------- датчики

class Afterburner:
    """Датчики MSI Afterburner: температуры, мощность, кулер, занятая видеопамять."""

    NAME_LEN = 260
    DATA_OFFSET = 1300

    def __init__(self):
        self.section = _SharedSection("MAHMSharedMemory")
        self.available = False
        self.sensors = {}
        self._parsed_at = 0.0
        self._interval = 0.15

    def _parse(self):
        if not self.section.open():
            return False
        if self.section.raw(0, 4) not in (b"MAHM", b"MHAM"):
            return False
        header_size, num_entries, entry_size = self.section.dwords(8, 3)
        if not (16 <= header_size < 4096 and 0 < num_entries < 512 and 260 < entry_size < 8192):
            return False
        found = {}
        for i in range(num_entries):
            base = header_size + i * entry_size
            name = _text(self.section.raw(base, self.NAME_LEN))
            if not name:
                continue
            found[name.lower()] = float(
                ctypes.cast(self.section.view + base + self.DATA_OFFSET,
                            ctypes.POINTER(ctypes.c_float))[0])
        self.sensors = found
        self.available = bool(found)
        return self.available

    def sample(self):
        """Перечитывает общую память Afterburner: датчики обновляются ~каждые 150 мс."""
        try:
            now = time.monotonic()
            if not self.available or now - self._parsed_at >= self._interval:
                self._parse()
                self._parsed_at = now
            return self.sensors if self.available else None
        except Exception:
            self.available = False
            self.section.close()
            return None

    def pick(self, *needles):
        for name, value in self.sensors.items():
            if all(n in name for n in needles):
                return value
        return None


class Hwinfo:
    """Температуры и мощности из HWiNFO64 (нужен Shared Memory Support)."""

    NAME = "Global\\HWiNFO_SENSORS_SHARED_MEM2"

    def __init__(self):
        self.section = _SharedSection(self.NAME)
        self.available = False
        self.values = []

    def _parse(self):
        if not self.section.open():
            return False
        if self.section.raw(0, 4) not in (b"HWiS", b"HWiN", b"SiWH"):
            return False
        try:
            off_sens, size_sens, num_sens, off_read, size_read, num_read = self.section.dwords(24, 6)
            if not (0 < num_sens < 4096 and 0 < num_read < 65536):
                return False
            if not (0 < size_sens < 4096 and 0 < size_read < 4096):
                return False
            names = [_text(self.section.raw(off_sens + i * size_sens + 8, 128)) for i in range(num_sens)]
            out = []
            for i in range(num_read):
                base = off_read + i * size_read
                blob = self.section.raw(base, min(size_read, 340))
                sensor_index = struct.unpack_from("<I", blob, 4)[0]
                if sensor_index >= len(names):
                    continue
                if size_read >= 300:
                    label, unit = _text(blob[12:140]), _text(blob[268:284])
                    value = struct.unpack_from("<d", blob, 288)[0]
                else:
                    label, unit = _text(blob[12:140]), _text(blob[140:156])
                    value = struct.unpack_from("<d", blob, 160)[0]
                out.append(((names[sensor_index] + " " + label).strip(), unit, value))
            self.values = out
            self.available = len(out) > 0
        except Exception:
            self.available = False
        return self.available

    def sample(self):
        try:
            return self.values if self._parse() else None
        except Exception:
            self.available = False
            self.section.close()
            return None


class HardwareMonitorWmi:
    """Температуры из LibreHardwareMonitor / OpenHardwareMonitor через WMI."""

    def __init__(self):
        self.namespace = None
        self.gpu_temp = None
        self.cpu_temp = None

    def _detect(self):
        for ns in ("root/LibreHardwareMonitor", "root/OpenHardwareMonitor"):
            try:
                rc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     f"if (Get-CimClass -Namespace {ns} -ClassName Sensor -ErrorAction SilentlyContinue) {{'yes'}}"],
                    capture_output=True, text=True, timeout=8, creationflags=0x08000000)
                if "yes" in rc.stdout:
                    self.namespace = ns
                    return ns
            except Exception:
                continue
        return None

    def poll(self):
        ns = self.namespace or self._detect()
        if not ns:
            self.gpu_temp = self.cpu_temp = None
            return
        try:
            script = (f"Get-CimInstance -Namespace {ns} -ClassName Sensor -ErrorAction SilentlyContinue | "
                      "Where-Object {$_.SensorType -eq 'Temperature'} | "
                      "ForEach-Object { \"$($_.Name)|$([math]::Round($_.Value,1))\" }")
            rc = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                                capture_output=True, text=True, timeout=10, creationflags=0x08000000)
            gpu = cpu = None
            for line in rc.stdout.splitlines():
                name, _, raw = line.partition("|")
                try:
                    value = float(raw.replace(",", "."))
                except ValueError:
                    continue
                low = name.lower()
                if "gpu" in low and ("core" in low or "hot spot" in low or "edge" in low):
                    gpu = value if gpu is None else max(gpu, value)
                elif "cpu" in low and ("package" in low or "tctl" in low or "core" in low):
                    cpu = value if cpu is None else max(cpu, value)
            self.gpu_temp, self.cpu_temp = gpu, cpu
        except Exception:
            self.gpu_temp = self.cpu_temp = None


GPU_WORDS = ("gpu", "видео", "графическ", "graphics")
CPU_WORDS = ("cpu", "процессор", "processor")


def _has(text, words):
    return any(w in text for w in words)


class Metrics:
    """Собирает метрики в отдельном потоке и отдаёт снимок для отрисовки."""

    def __init__(self):
        adapter = adapter_info()
        self.lock = threading.Lock()
        self.data = {
            "gpu_load": None, "gpu_temp": None, "gpu_power": None, "fan": None,
            "vram_used": None, "vram_total": adapter["dedicated"] or None,
            "cpu_load": None, "cpu_temp": None,
            "ram_used": None, "ram_total": None,
            "gpu_name": adapter["name"],
            "shared_mem": adapter["shared"],
            "sources": [],
        }
        self.pdh = Pdh()
        self.ab = Afterburner()
        self.hwinfo = Hwinfo()
        self.hwm = HardwareMonitorWmi()
        self._cpu_prev = None

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="metrics").start()
        threading.Thread(target=self._temps_loop, daemon=True, name="temps").start()

    def snapshot(self):
        with self.lock:
            data = dict(self.data)
            data["sources"] = list(self.data["sources"])
        return data

    def _loop(self):
        while True:
            sample = {}
            sources = set()
            try:
                self.pdh.collect()
                sum_3d = 0.0
                peak = 0.0
                for name, value in self.pdh.values(r"\GPU Engine(*)\Utilization Percentage"):
                    low = name.lower()
                    if "engtype_3d" in low:
                        sum_3d += value
                    peak = max(peak, value)
                if sum_3d or peak:
                    sample["gpu_load"] = min(100.0, sum_3d if sum_3d else peak)
                    sources.add("Windows")

                vram = self.pdh.values(r"\GPU Adapter Memory(*)\Dedicated Usage")
                if vram:
                    dedicated = [v for n, v in vram if "_part_" not in n.lower()]
                    sample["vram_used"] = max(dedicated) if dedicated else max(v for _, v in vram)

                now = _system_times()
                if self._cpu_prev:
                    idle_d = now[0] - self._cpu_prev[0]
                    total_d = now[1] - self._cpu_prev[1]
                    if total_d > 0:
                        sample["cpu_load"] = max(0.0, min(100.0, 100.0 * (1.0 - idle_d / total_d)))
                self._cpu_prev = now

                total_ram, used_ram = memory_info()
                sample["ram_total"] = total_ram
                sample["ram_used"] = used_ram
            except Exception:
                log_error()

            sensors = None
            try:
                sensors = self.ab.sample()
                if sensors:
                    sources.add("Afterburner")
                    temp = sensors.get("gpu temperature")
                    if temp is not None and temp > 0:
                        sample["gpu_temp"] = temp
                    cpu_temp = sensors.get("cpu temperature")
                    if cpu_temp is None:
                        cpu_temps = [v for k, v in sensors.items()
                                     if k.startswith("cpu") and "temperature" in k]
                        cpu_temp = max(cpu_temps) if cpu_temps else None
                    if cpu_temp is not None and cpu_temp > 0:
                        sample["cpu_temp"] = cpu_temp
                    power = sensors.get("power")
                    if power is not None:
                        sample["gpu_power"] = power
                    fan = sensors.get("fan tachometer") or sensors.get("fan speed")
                    if fan:
                        sample["fan"] = fan
                    if sample.get("vram_used") is None and sensors.get("memory usage"):
                        sample["vram_used"] = sensors["memory usage"] * 1024 * 1024
            except Exception:
                log_error()

            try:
                readings = self.hwinfo.sample()
                if readings:
                    sources.add("HWiNFO")
                    self._read_hwinfo(readings, sample)
            except Exception:
                log_error()

            if self.hwm.gpu_temp is not None:
                sample.setdefault("gpu_temp", self.hwm.gpu_temp)
                sources.add("LibreHardwareMonitor")
            if self.hwm.cpu_temp is not None:
                sample.setdefault("cpu_temp", self.hwm.cpu_temp)
                sources.add("LibreHardwareMonitor")

            with self.lock:
                for key in ("gpu_load", "gpu_temp", "gpu_power", "fan", "vram_used",
                            "cpu_load", "cpu_temp", "ram_used", "ram_total"):
                    self.data[key] = sample.get(key)
                self.data["sources"] = sorted(sources) if sources else []
            time.sleep(0.3)

    @staticmethod
    def _read_hwinfo(readings, sample):
        def pick(unit_part, words, extra=None, exclude=()):
            best = None
            for full, unit, value in readings:
                low = full.lower()
                if unit_part and unit_part not in unit:
                    continue
                if not _has(low, words):
                    continue
                if extra and not _has(low, extra):
                    continue
                if exclude and _has(low, exclude):
                    continue
                if value is None or value != value or abs(value) > 1e6 or value <= 0:
                    continue
                best = value
                if "hot spot" in low or "tctl" in low or "package" in low:
                    break
            return best

        if sample.get("gpu_temp") is None:
            sample["gpu_temp"] = pick("°C", GPU_WORDS, ("temp", "температур"))
        if sample.get("cpu_temp") is None:
            sample["cpu_temp"] = pick("°C", CPU_WORDS, ("temp", "температур"), ("gpu",))
        if sample.get("gpu_power") is None:
            sample["gpu_power"] = pick("W", GPU_WORDS, ("power", "мощност"))
        if sample.get("fan") is None:
            sample["fan"] = pick("RPM", ("",), ("fan", "вентил", "кулер"))

    def _temps_loop(self):
        while True:
            try:
                if process_running("LibreHardwareMonitor") or process_running("OpenHardwareMonitor"):
                    self.hwm.poll()
                else:
                    self.hwm.gpu_temp = self.hwm.cpu_temp = None
            except Exception:
                log_error()
            time.sleep(5.0)


# -------------------------------------------------------------------- окно

HOTKEY_LOCK = 1
HOTKEY_HIDE = 2
HOTKEY_ALPHA = 3
HOTKEY_QUIT = 4
HOTKEY_COMPACT = 5

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
LWA_COLORKEY = 0x1
LWA_ALPHA = 0x2

u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
u32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
u32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]


class Overlay:
    WIDTH = 268

    def __init__(self):
        import tkinter as tk
        self.tk = tk
        self.cfg = load_config()
        self.metrics = Metrics()
        self.scale = float(self.cfg.get("scale") or 1.0)
        self.alpha = float(self.cfg.get("alpha") or 0.9)
        self.locked = bool(self.cfg.get("locked"))
        self.compact = bool(self.cfg.get("compact"))
        self.visible = True
        self.temp_history = deque(maxlen=64)
        self._drag = None
        self._pumping = False
        self._topmost_tick = 0

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_TITLE)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self.alpha)
        try:
            self.root.attributes("-transparentcolor", KEY_COLOR)
        except tk.TclError:
            pass
        self.root.configure(bg=KEY_COLOR)
        self.canvas = tk.Canvas(self.root, bg=KEY_COLOR, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)

        self.root.geometry(f"{self._px(self.WIDTH)}x{self._px(120)}+40+40")
        self.root.update_idletasks()
        self._place()
        self.root.deiconify()

        self._bind_events()
        self._register_hotkeys()
        self.metrics.start()

        self._menu = self._build_menu()
        self._render()
        self.root.after(150, self._pump_hotkeys)
        self.root.after(250, self._tick)
        self.root.after(2500, self._maybe_show_hint)

    def _px(self, value):
        return int(round(value * self.scale))

    def _hwnd(self):
        hwnd = self.root.winfo_id()
        parent = u32.GetParent(hwnd)
        return parent or hwnd

    # -- поведение окна
    def _layered(self):
        try:
            u32.SetLayeredWindowAttributes(self._hwnd(), 0x00010101, int(self.alpha * 255),
                                           LWA_COLORKEY | LWA_ALPHA)
        except Exception:
            log_error()

    def _apply_click_through(self):
        try:
            hwnd = self._hwnd()
            style = u32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
            style |= WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            if self.locked:
                style |= WS_EX_TRANSPARENT
            else:
                style &= ~WS_EX_TRANSPARENT
            u32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style)
            u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0020 | 0x0010)
        except Exception:
            log_error()
        self._layered()

    def _keep_on_top(self):
        try:
            u32.SetWindowPos(self._hwnd(), -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass

    def _place(self):
        x, y = self.cfg.get("x"), self.cfg.get("y")
        if x is None or y is None:
            x = max(0, self.root.winfo_screenwidth() - self._px(self.WIDTH) - self._px(24))
            y = self._px(24)
        self.root.geometry(f"+{int(x)}+{int(y)}")

    def _register_hotkeys(self):
        mods = 0x0001 | 0x0002 | 0x4000
        for hk_id, vk in ((HOTKEY_LOCK, 0x77), (HOTKEY_HIDE, 0x78), (HOTKEY_ALPHA, 0x79),
                          (HOTKEY_QUIT, 0x7A), (HOTKEY_COMPACT, 0x76)):
            u32.RegisterHotKey(None, hk_id, mods, vk)
        self._pumping = True

    def _pump_hotkeys(self):
        class _Msg(ctypes.Structure):
            _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM),
                        ("lParam", wt.LPARAM), ("time", wt.DWORD), ("pt", wt.POINT)]

        msg = _Msg()
        while u32.PeekMessageW(ctypes.byref(msg), None, 0x0312, 0x0312, 1):
            self._on_hotkey(msg.wParam)
        if self._pumping:
            self.root.after(120, self._pump_hotkeys)

    def _on_hotkey(self, hk_id):
        if hk_id == HOTKEY_LOCK:
            self._toggle_lock()
        elif hk_id == HOTKEY_HIDE:
            self._toggle_visible()
        elif hk_id == HOTKEY_ALPHA:
            self._cycle_alpha()
        elif hk_id == HOTKEY_COMPACT:
            self._toggle_compact()
        elif hk_id == HOTKEY_QUIT:
            self._quit()

    # -- мышь и меню
    def _bind_events(self):
        self.canvas.bind("<Button-1>", self._drag_start)
        self.canvas.bind("<B1-Motion>", self._drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._drag_end)
        self.canvas.bind("<Double-Button-1>", lambda e: self._toggle_compact())
        self.canvas.bind("<Button-3>", self._show_menu)

    def _drag_start(self, event):
        if self.locked:
            return
        self._drag = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())

    def _drag_move(self, event):
        if not self._drag or self.locked:
            return
        dx = event.x_root - self._drag[0]
        dy = event.y_root - self._drag[1]
        self.root.geometry(f"+{self._drag[2] + dx}+{self._drag[3] + dy}")

    def _drag_end(self, _event):
        if not self._drag:
            return
        self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
        self._drag = None
        save_config(self.cfg)

    def _show_menu(self, event):
        if self.locked:
            return
        self._menu.tk_popup(event.x_root, event.y_root)

    def _toggle_lock(self):
        self.locked = not self.locked
        self.cfg["locked"] = self.locked
        save_config(self.cfg)
        self._apply_click_through()
        self._sync_menu()

    def _toggle_visible(self):
        self.visible = not self.visible
        if self.visible:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
            self._apply_click_through()
        else:
            self.root.withdraw()

    def _toggle_compact(self):
        self.compact = not self.compact
        self.cfg["compact"] = self.compact
        save_config(self.cfg)
        self._sync_menu()

    def _cycle_alpha(self):
        steps = [1.0, 0.9, 0.75, 0.6, 0.45]
        idx = min(range(len(steps)), key=lambda i: abs(steps[i] - self.alpha))
        self._set_alpha(steps[(idx + 1) % len(steps)])

    def _set_alpha(self, value):
        self.alpha = value
        self.cfg["alpha"] = value
        save_config(self.cfg)
        self.root.attributes("-alpha", value)
        self._layered()
        self._sync_menu()

    def _set_scale(self, value):
        self.scale = value
        self.cfg["scale"] = value
        save_config(self.cfg)
        self.root.geometry(f"{self._px(self.WIDTH)}x{self._px(120)}")
        self._sync_menu()

    def _toggle_row(self, key):
        self.cfg["rows"][key] = not self.cfg["rows"].get(key, True)
        save_config(self.cfg)
        self._sync_menu()

    def _reset_position(self):
        self.cfg["x"] = self.cfg["y"] = None
        self._place()
        save_config(self.cfg)

    def _open_readme(self):
        path = os.path.join(BASE, "README.md")
        if os.path.exists(path):
            os.startfile(path)

    def _maybe_show_hint(self):
        """Один раз объясняет, откуда берутся градусы, если датчиков нет."""
        try:
            if self.cfg.get("hint_shown"):
                return
            if self.metrics.snapshot().get("gpu_temp") is not None:
                self.cfg["hint_shown"] = True
                save_config(self.cfg)
                return
            self._show_hint()
        except Exception:
            log_error()

    def _show_hint(self):
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("MiniStat — откуда берутся градусы")
        win.configure(bg=PANEL_BG)
        win.resizable(False, False)
        width, height = 430, 268
        x = max(20, (win.winfo_screenwidth() - width) // 2)
        y = max(20, (win.winfo_screenheight() - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")
        win.attributes("-topmost", True)

        def close():
            self.cfg["hint_shown"] = True
            save_config(self.cfg)
            win.destroy()

        tk.Label(
            win, justify="left", anchor="nw", bg=PANEL_BG, fg=TXT, font=("Segoe UI", 10),
            text=("Windows не отдаёт температуру видеокарты напрямую, поэтому вместо\n"
                  "градусов в панели прочерк.\n\n"
                  "Чтобы появились градусы, мощность и кулер:\n"
                  "1. Установите MSI Afterburner (бесплатно).\n"
                  "2. Запустите его и оставьте работать.\n"
                  "3. Перезапустите MiniStat.\n\n"
                  "Подойдёт и HWiNFO с включённым Shared Memory Support."),
        ).pack(fill="both", expand=True, padx=16, pady=(14, 6))

        row = tk.Frame(win, bg=PANEL_BG)
        row.pack(fill="x", padx=16, pady=(0, 14))
        tk.Button(row, text="Скачать Afterburner", command=lambda: webbrowser.open(
            "https://www.msi.com/Landing/afterburner/graphics-cards"),
            bg="#1F6FEB", fg="#FFFFFF", activebackground="#388BFD", activeforeground="#FFFFFF",
            bd=0, padx=12, pady=6).pack(side="left")
        tk.Button(row, text="Понятно", command=close, bg="#21262D", fg=TXT,
                  activebackground="#30363D", activeforeground=TXT,
                  bd=0, padx=14, pady=6).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", close)

    def _quit(self):
        self._pumping = False
        self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
        save_config(self.cfg)
        try:
            self.root.destroy()
        except Exception:
            pass

    def _build_menu(self):
        tk = self.tk
        menu = tk.Menu(self.root, tearoff=0, bg="#151B23", fg=TXT, activebackground="#1F6FEB",
                       activeforeground="#FFFFFF", bd=0)
        self.lock_var = tk.BooleanVar(value=self.locked)
        self.compact_var = tk.BooleanVar(value=self.compact)
        menu.add_checkbutton(label="Закрепить (клики сквозь)", variable=self.lock_var,
                             command=self._toggle_lock)
        menu.add_checkbutton(label="Компактный вид", variable=self.compact_var,
                             command=self._toggle_compact)
        menu.add_separator()

        alpha_menu = tk.Menu(menu, tearoff=0, bg="#151B23", fg=TXT, activebackground="#1F6FEB",
                             activeforeground="#FFFFFF")
        for label, value in (("100%", 1.0), ("90%", 0.9), ("75%", 0.75), ("60%", 0.6), ("45%", 0.45)):
            alpha_menu.add_radiobutton(label=label, value=value,
                                       command=lambda v=value: self._set_alpha(v))
        menu.add_cascade(label="Прозрачность", menu=alpha_menu)

        scale_menu = tk.Menu(menu, tearoff=0, bg="#151B23", fg=TXT, activebackground="#1F6FEB",
                             activeforeground="#FFFFFF")
        for label, value in (("Мелкий 90%", 0.9), ("Обычный 100%", 1.0), ("Крупный 115%", 1.15)):
            scale_menu.add_radiobutton(label=label, value=value,
                                       command=lambda v=value: self._set_scale(v))
        menu.add_cascade(label="Размер", menu=scale_menu)

        rows_menu = tk.Menu(menu, tearoff=0, bg="#151B23", fg=TXT, activebackground="#1F6FEB",
                            activeforeground="#FFFFFF")
        for key, title in (("gpu", "Загрузка GPU"), ("vram", "Видеопамять"),
                           ("cpu", "Процессор"), ("ram", "Память"), ("power", "Мощность")):
            rows_menu.add_checkbutton(label=title, command=lambda k=key: self._toggle_row(k))
        menu.add_cascade(label="Строки", menu=rows_menu)

        menu.add_separator()
        menu.add_command(label="Вернуть в угол", command=self._reset_position)
        menu.add_command(label="Датчики и настройка", command=self._open_readme)
        menu.add_separator()
        menu.add_command(label="Выход", command=self._quit)
        return menu

    def _sync_menu(self):
        try:
            self.lock_var.set(self.locked)
            self.compact_var.set(self.compact)
        except Exception:
            pass

    # -- отрисовка
    def _round_rect(self, x1, y1, x2, y2, r, **kwargs):
        import math
        pts = []
        for cx, cy, start in ((x2 - r, y1 + r, -90), (x2 - r, y2 - r, 0),
                              (x1 + r, y2 - r, 90), (x1 + r, y1 + r, 180)):
            for step in range(0, 91, 10):
                angle = math.radians(start + step)
                pts.extend((cx + r * math.cos(angle), cy + r * math.sin(angle)))
        return self.canvas.create_polygon(pts, **kwargs)

    @staticmethod
    def _load_color(value):
        if value is None:
            return MUTED
        if value >= 95:
            return BAD
        if value >= 80:
            return WARN
        return TXT

    @staticmethod
    def _temp_color(value):
        if value is None:
            return DIM
        if value >= 88:
            return BAD
        if value >= 78:
            return WARN
        return GOOD

    @staticmethod
    def _gb(value):
        return f"{value / (1024 ** 3):.1f}".replace(".", ",")

    def _render(self):
        data = self.metrics.snapshot()
        s = self._px
        pad = s(12)
        width = s(self.WIDTH)
        rows_cfg = self.cfg["rows"]

        temp = data.get("gpu_temp")
        if temp is not None:
            self.temp_history.append(temp)

        rows = []
        if not self.compact:
            if rows_cfg.get("gpu", True):
                rows.append("gpu")
            if rows_cfg.get("vram", True):
                rows.append("vram")
            if rows_cfg.get("cpu", True):
                rows.append("cpu")
            if rows_cfg.get("ram", True):
                rows.append("ram")
            if rows_cfg.get("power", True) and (data.get("gpu_power") is not None
                                                or data.get("fan") is not None):
                rows.append("power")

        header_h = s(56)
        row_h = s(23)
        footer_h = 0 if self.compact else s(16)
        height = pad + header_h + row_h * len(rows) + footer_h + s(6)

        self.canvas.delete("all")
        self._round_rect(0.5, 0.5, width - 0.5, height - 0.5, s(10),
                         fill=PANEL_BG, outline=PANEL_EDGE, width=1)

        self._draw_header(pad, width - pad, header_h, temp)

        y = pad + header_h
        for key in rows:
            self._draw_row(key, y, pad, width - pad, row_h, data)
            y += row_h

        if not self.compact:
            self._draw_footer(y + s(2), pad, width - pad, data)

        self.root.geometry(f"{width}x{height}")

    def _draw_header(self, pad, right, header_h, temp):
        s = self._px
        title = f"{temp:.0f}" if temp is not None else "—"
        number = self.canvas.create_text(pad, pad - s(3), anchor="nw", text=title,
                                         fill=self._temp_color(temp),
                                         font=("Segoe UI", -s(34), "bold"))
        bbox = self.canvas.bbox(number) or (pad, pad, pad + s(46), pad + s(34))
        unit = self.canvas.create_text(bbox[2] + s(2), bbox[3] - s(6), anchor="sw", text="°C",
                                       fill=MUTED, font=("Segoe UI", -s(14), "bold"))
        unit_box = self.canvas.bbox(unit) or (bbox[2], pad, bbox[2] + s(20), pad + s(20))
        self.canvas.create_text(unit_box[2] + s(6), bbox[3] - s(5), anchor="sw", text="GPU",
                                fill=MUTED, font=("Segoe UI", -s(11)))

        graph_x1 = max(unit_box[2] + s(24), right - s(100))
        if right - graph_x1 > s(30) and len(self.temp_history) > 1:
            self._draw_graph(graph_x1, pad + s(4), right, pad + s(40), temp)

    def _draw_graph(self, x1, y1, x2, y2, temp):
        values = list(self.temp_history)
        low, high = 30.0, max(max(values), 80.0)
        span = max(high - low, 1.0)
        step = (x2 - x1) / max(len(values) - 1, 1)
        points = []
        for i, value in enumerate(values):
            px = x1 + i * step
            py = y2 - ((min(max(value, low), high) - low) / span) * (y2 - y1)
            points.extend((px, py))
        color = self._temp_color(temp)
        area = [x1, y2] + points + [x2, y2]
        self.canvas.create_polygon(area, fill="#141C24", outline="")
        self.canvas.create_line(*points, fill=color, width=1.6, smooth=True)

    def _draw_row(self, key, y, x_left, x_right, row_h, data):
        s = self._px
        cy = y + row_h * 0.42
        font_label = ("Segoe UI", -s(12))
        font_value = ("Segoe UI", -s(13), "bold")
        col2 = x_right
        col1 = x_right - s(74)

        def label(text):
            self.canvas.create_text(x_left, cy, anchor="w", text=text, fill=MUTED, font=font_label)

        def value(text, color, x):
            self.canvas.create_text(x, cy, anchor="e", text=text, fill=color, font=font_value)

        def bar(ratio, color):
            if ratio is None:
                return
            by = y + row_h - s(4)
            bh = s(3)
            self.canvas.create_rectangle(x_left, by, x_right, by + bh, fill="#1C2634", outline="")
            fill_to = x_left + max(0.0, min(1.0, ratio)) * (x_right - x_left)
            if fill_to > x_left:
                self.canvas.create_rectangle(x_left, by, fill_to, by + bh, fill=color, outline="")

        if key == "gpu":
            label("GPU")
            load = data.get("gpu_load")
            value(f"{load:.0f}%" if load is not None else "—", self._load_color(load), col2)
            bar(None if load is None else load / 100.0, ACCENT)
        elif key == "vram":
            label("VRAM")
            used, total = data.get("vram_used"), data.get("vram_total")
            if used is None:
                value("—", MUTED, col2)
            elif total:
                value(f"{self._gb(used)} / {self._gb(total)} ГБ", TXT, col2)
                bar(min(1.0, used / total), "#8957E5")
            else:
                value(f"{self._gb(used)} ГБ", TXT, col2)
        elif key == "cpu":
            label("CPU")
            load, cpu_temp = data.get("cpu_load"), data.get("cpu_temp")
            value(f"{load:.0f}%" if load is not None else "—", self._load_color(load), col1)
            value(f"{cpu_temp:.0f}°C" if cpu_temp is not None else "—",
                  self._temp_color(cpu_temp), col2)
            bar(None if load is None else load / 100.0, ACCENT)
        elif key == "ram":
            label("RAM")
            used, total = data.get("ram_used"), data.get("ram_total")
            if used is None or not total:
                value("—", MUTED, col2)
            else:
                value(f"{self._gb(used)} / {self._gb(total)} ГБ", TXT, col2)
                bar(min(1.0, used / total), "#8957E5")
        elif key == "power":
            label("PWR")
            power, fan = data.get("gpu_power"), data.get("fan")
            value(f"{power:.0f} W" if power is not None else "—", TXT, col1)
            value(f"{fan:.0f} RPM" if fan is not None else "—", MUTED, col2)

    def _draw_footer(self, y, x_left, x_right, data):
        s = self._px
        has_temp = data.get("gpu_temp") is not None
        sources = [src for src in data.get("sources", []) if src != "Windows"]
        if not has_temp:
            text, color = "датчиков нет: запусти Afterburner или HWiNFO", WARN
        elif sources:
            text, color = " · ".join(sources), DIM
        else:
            text, color = "температуры: датчики не найдены", WARN
        self.canvas.create_text(x_left, y + s(2), anchor="nw", text=text[:44],
                                fill=color, font=("Segoe UI", -s(10)))

    def _tick(self):
        try:
            self._render()
            self._topmost_tick += 1
            if self._topmost_tick % 10 == 0:
                self._keep_on_top()
        except Exception:
            log_error()
        self.root.after(400, self._tick)

    def run(self):
        self._apply_click_through()
        self.root.mainloop()


# --------------------------------------------------------------------- CLI

def check():
    """Печатает, какие источники данных доступны на этом компьютере."""
    adapter = adapter_info()
    print(f"{APP_TITLE} {VERSION}")
    print("GPU:", adapter["name"] or "не определён")
    print("VRAM:", round(adapter["dedicated"] / 2 ** 20), "МБ выделенной,",
          round(adapter["shared"] / 2 ** 20), "МБ общей")

    metrics = Metrics()
    print("Afterburner:", "да" if metrics.ab.sample() else "нет")
    print("HWiNFO:", "да" if metrics.hwinfo.sample() else "нет (не запущен или выключен Shared Memory)")
    if process_running("LibreHardwareMonitor") or process_running("OpenHardwareMonitor"):
        metrics.hwm.poll()
        print("LibreHardwareMonitor: GPU", metrics.hwm.gpu_temp, "CPU", metrics.hwm.cpu_temp)
    else:
        print("LibreHardwareMonitor: не запущен")

    metrics.pdh.collect()
    time.sleep(0.5)
    metrics.pdh.collect()
    engines = metrics.pdh.values(r"\GPU Engine(*)\Utilization Percentage")
    load_3d = sum(v for n, v in engines if "engtype_3d" in n.lower())
    print("Загрузка GPU (3D):", round(min(100.0, load_3d), 1), "%")
    vram = metrics.pdh.values(r"\GPU Adapter Memory(*)\Dedicated Usage")
    if vram:
        print("Занято видеопамяти:", round(max(v for _, v in vram) / 2 ** 20), "МБ")

    a = _system_times()
    time.sleep(0.5)
    b = _system_times()
    print("CPU:", round(100 * (1 - (b[0] - a[0]) / max(b[1] - a[1], 1)), 1), "%")
    total_ram, used_ram = memory_info()
    print("RAM:", round(used_ram / 2 ** 30, 1), "/", round(total_ram / 2 ** 30, 1), "ГБ")


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    if "--check" in sys.argv or "--probe" in sys.argv:
        check()
        return

    try:
        Overlay().run()
    except Exception:
        log_error()
        raise


if __name__ == "__main__":
    main()
