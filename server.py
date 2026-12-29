#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""PC Monitor Workbench · LAN service + direct sensor collection (Windows / Python 3.10+, stdlib, no third-party monitoring software)

Direct data sources (no monitoring software required):
  - CPU temperature / package power  PawnIO kernel driver (requires admin):
        AMD   → AMDFamily17 module, SMN 0x00059800 temperature; MSR 0xC0010299 unit + 0xC001029B package energy
        Intel → IntelMSR module, MSR 0x1B1/0x1A2 package DTS temperature; MSR 0x606 unit + 0x611 RAPL package energy
  - GPU (NVIDIA dGPU)    NVIDIA NVML (nvml.dll, driver-provided): temperature, power, fan, utilization, VRAM
  - GPU (AMD dGPU)       AMD ADL (atiadlxx.dll): OverdriveN temperature + PMLog ASIC_POWER/GFX_POWER power, fan, core/VRAM clocks
  - GPU (iGPU / APU)     AMD ADL: PMLog temperature + core clock (GFXCLK); no independent power or VRAM clock
  - CPU fan speed  Motherboard Super I/O hardware monitor (PawnIO + LpcIO, requires admin): Nuvoton NCT677x/NCT679x/NCT668x, ITE IT87xx
  - GPU utilization / VRAM    NVML when available; otherwise Windows performance counters GPU Engine / GPU Adapter Memory
  - CPU load      Windows performance counter  \Processor(*)\% Processor Time
  - CPU effective clock  \Processor Information(_Total)\% Processor Performance × Processor Frequency
  - Memory usage  GlobalMemoryStatusEx
  - Disk throughput      \PhysicalDisk(_Total)\Disk Read/Write Bytes/sec, % Disk Time
  - Network throughput / link speed  \Network Interface(*)\Bytes Received/Sent/sec, Current Bandwidth

Sources requiring admin (degrade to null without elevation; page shows "—" and never fabricates):
  CPU temperature, CPU package power, CPU fan speed (PawnIO device is admin-only)
Items with no direct interface on this machine:

Usage:  python server.py [port]     default 188 (override: CLI > PORT env > %APPDATA%\PC-Monitor\config.json), binds 0.0.0.0
        PC-Monitor.exe [port]     PyInstaller build, double-click (admin manifest); port is editable in the window and remembered
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ui_i18n import LANGUAGE_CODES

if os.name == "nt":
    import msvcrt

# PyInstaller one-file mode: resources unpack to sys._MEIPASS; app dir is where sys.executable lives
FROZEN = bool(getattr(sys, "frozen", False))
BASE_DIR = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(os.path.abspath(sys.executable)) if FROZEN else BASE_DIR
PAGE_FILE = os.path.join(BASE_DIR, "pc-monitor-workbench.html")
DEFAULT_PORT = 188
# Windows does not restrict ports below 1024, so short ports like 188 are allowed
PORT_MIN = 1
PORT_MAX = 65535
HOST = "0.0.0.0"

# --------------------------------------------------------------------------
# Persisted config (port, language): %APPDATA%\PC-Monitor\config.json
# Port precedence: CLI arg > PORT env > config file > default 188
# --------------------------------------------------------------------------
_CONFIG_LOCK = threading.RLock()


def config_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "PC-Monitor")


def config_path():
    return os.path.join(config_dir(), "config.json")


def load_config():
    try:
        with _CONFIG_LOCK, open(config_path(), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_config(patch):
    try:
        os.makedirs(config_dir(), exist_ok=True)
        # A standalone service can share this file with the desktop process.
        with _CONFIG_LOCK, open(config_path() + ".lock", "a+b") as lock:
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            cfg = load_config()
            cfg.update(patch or {})
            tmp = config_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, config_path())
        return True
    except Exception:
        return False


def shared_language():
    lang = load_config().get("lang")
    return lang if lang in LANGUAGE_CODES else None


def valid_port(p):
    try:
        p = int(p)
    except (TypeError, ValueError):
        return None
    return p if PORT_MIN <= p <= PORT_MAX else None


def resolve_port():
    for cand in (sys.argv[1] if len(sys.argv) > 1 else None, os.environ.get("PORT")):
        if cand not in (None, ""):
            p = valid_port(cand)
            if p:
                return p
    return valid_port(load_config().get("port")) or DEFAULT_PORT


PORT = resolve_port()
SAMPLE_INTERVAL = 1.0

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
pdh = ctypes.WinDLL("pdh", use_last_error=True)

# --------------------------------------------------------------------------
# Basic helpers
# --------------------------------------------------------------------------
def _round(v, n=2):
    return None if v is None else round(float(v), n)


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def host_name():
    try:
        return socket.gethostname()
    except Exception:
        return "PC"


def cpu_name():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except Exception:
        return "CPU"


def physical_cores():
    try:
        fn = k32.GetLogicalProcessorInformationEx
        fn.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
        fn.restype = wt.BOOL
        size = wt.DWORD(0)
        fn(0, None, ctypes.byref(size))  # RelationProcessorCore = 0
        if size.value == 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if not fn(0, buf, ctypes.byref(size)):
            return None
        raw = bytes(buf[:size.value])
        off, n = 0, 0
        while off + 8 <= len(raw):
            rel, sz = struct.unpack_from("<II", raw, off)
            if sz <= 0:
                break
            if rel == 0:
                n += 1
            off += sz
        return n or None
    except Exception:
        return None


# --------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------
class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def read_memory():
    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(m)
    if not k32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return None
    total_gb = m.ullTotalPhys / (1024.0 ** 3)
    avail_gb = m.ullAvailPhys / (1024.0 ** 3)
    out = {
        "load": int(m.dwMemoryLoad),
        "totalGB": _round(total_gb, 1),
        "usedGB": _round(total_gb - avail_gb, 1),
        "availGB": _round(avail_gb, 1),
    }
    try:
        hw = memory_hardware()
    except Exception:  # noqa: BLE001
        hw = {}
    if hw:
        out.update({
            "type": hw.get("type"),
            "freqMhz": hw.get("freqMhz"),
            "ratedMhz": hw.get("ratedMhz"),
            "moduleCount": hw.get("count"),
            "moduleTotalGB": hw.get("totalGB"),
            "label": hw.get("label"),
        })
    return out


# --------------------------------------------------------------------------
# PDH performance counters (English counter names work on localized Windows too)
# --------------------------------------------------------------------------
PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2
PDH_CSTATUS_VALID_DATA = 0x00000000
PDH_CSTATUS_NEW_DATA = 0x00000001


class PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("pad", wt.DWORD), ("doubleValue", ctypes.c_double)]


class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", PDH_FMT_COUNTERVALUE)]


pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
pdh.PdhGetFormattedCounterArrayW.argtypes = [
    ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]


class PdhGroup:
    """A group of performance counters: one Collect call, all instance values read every second."""

    COUNTERS = [
        ("cpu_cores", r"\Processor(*)\% Processor Time"),
        ("cpu_perf", r"\Processor Information(_Total)\% Processor Performance"),
        ("cpu_freq", r"\Processor Information(_Total)\Processor Frequency"),
        ("gpu_util", r"\GPU Engine(*)\Utilization Percentage"),
        ("gpu_mem", r"\GPU Adapter Memory(*)\Dedicated Usage"),
        ("disk_read", r"\PhysicalDisk(_Total)\Disk Read Bytes/sec"),
        ("disk_write", r"\PhysicalDisk(_Total)\Disk Write Bytes/sec"),
        ("disk_busy", r"\PhysicalDisk(_Total)\% Disk Time"),
        ("net_rx", r"\Network Interface(*)\Bytes Received/sec"),
        ("net_tx", r"\Network Interface(*)\Bytes Sent/sec"),
        ("net_bw", r"\Network Interface(*)\Current Bandwidth"),
    ]

    def __init__(self):
        self.q = ctypes.c_void_p()
        self.handles = {}
        self.failed = {}
        self.ok = pdh.PdhOpenQueryW(None, None, ctypes.byref(self.q)) == 0
        if not self.ok:
            return
        for key, path in self.COUNTERS:
            h = ctypes.c_void_p()
            rc = pdh.PdhAddEnglishCounterW(self.q, path, None, ctypes.byref(h))
            if rc == 0:
                self.handles[key] = h
            else:
                self.failed[key] = "add rc=%#x" % (rc & 0xFFFFFFFF)

    def prime(self, wait=0.7):
        if self.ok:
            pdh.PdhCollectQueryData(self.q)
            time.sleep(wait)

    def collect(self):
        if self.ok:
            pdh.PdhCollectQueryData(self.q)

    def read_all(self):
        out = {}
        for key, h in self.handles.items():
            out[key] = self._read(h)
        return out

    @staticmethod
    def _read(handle):
        size = wt.DWORD(0)
        count = wt.DWORD(0)
        rc = pdh.PdhGetFormattedCounterArrayW(handle, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None)
        if (rc & 0xFFFFFFFF) != PDH_MORE_DATA or size.value == 0:
            return []
        buf = ctypes.create_string_buffer(size.value + 64)
        rc = pdh.PdhGetFormattedCounterArrayW(handle, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), buf)
        if rc != 0:
            return []
        arr = (PDH_FMT_COUNTERVALUE_ITEM_W * count.value).from_buffer(buf)
        items = []
        for i in range(count.value):
            st = arr[i].FmtValue.CStatus
            if st in (PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA):
                items.append((arr[i].szName or "", float(arr[i].FmtValue.doubleValue)))
        return items

    def close(self):
        if self.ok:
            pdh.PdhCloseQuery(self.q)
            self.ok = False


# --------------------------------------------------------------------------
# AMD ADL (graphics driver interface): iGPU / dGPU temperature, dGPU power and fan (PMLog)
# --------------------------------------------------------------------------
# iGPU (APU) name patterns: AMD Radeon(TM) Graphics / Radeon Vega 8 Graphics / Radeon(TM) 780M etc.
APU_NAME_RE = re.compile(
    r"(radeon(?:\(tm\))?\s+graphics|radeon\s+vega\s+\d+\s+graphics|vega\s+\d+\s+graphics"
    r"|radeon(?:\(tm\))?\s+\d{3}m)\b", re.I)
# dGPU name patterns: Radeon RX / Pro / VII / FirePro / Instinct / R9 / W6800 etc.
DGPU_NAME_RE = re.compile(r"\bRX\b|\bPro\b|FirePro|Instinct|\bVII\b|\bR[579]\b|\bW[679]\d{3}\b", re.I)


class _AdlSensor(ctypes.Structure):
    _fields_ = [("supported", ctypes.c_int), ("value", ctypes.c_int)]


class _AdlPmlogData(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("sensors", _AdlSensor * 256)]


class _AdlPmlogSupport(ctypes.Structure):
    _fields_ = [("sensors", ctypes.c_ushort * 256), ("reserved", ctypes.c_int * 16)]


class _AdlOdnPerf(ctypes.Structure):
    """ADLODNPerformanceStatus: iCoreClock / iMemoryClock are in 10 kHz units (40000 = 400 MHz)."""
    _fields_ = [(n, ctypes.c_int) for n in (
        "iCoreClock", "iMemoryClock", "iDCEFClock", "iGFXClock", "iUVDClock", "iVCEClock",
        "iGPUActivityPercent", "iCurrentCorePerformanceLevel", "iCurrentMemoryPerformanceLevel",
        "iCurrentDCEFPerformanceLevel", "iCurrentGFXPerformanceLevel", "iUVDPerformanceLevel",
        "iVCEPerformanceLevel", "iVDDC", "iVDDCI", "iMVDD", "iBusSpeed", "iBusLaneWidth",
        "iPCIExpressSpeed", "iPCIExpressLaneWidth", "iMaxCoreClock", "iMaxMemoryClock")] + [
        ("iReserved", ctypes.c_int * 6)]


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


class _DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [
        ("Description", ctypes.c_wchar * 128),
        ("VendorId", ctypes.c_uint),
        ("DeviceId", ctypes.c_uint),
        ("SubSysId", ctypes.c_uint),
        ("Revision", ctypes.c_uint),
        ("DedicatedVideoMemory", ctypes.c_size_t),
        ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t),
        ("AdapterLuid", ctypes.c_int64),
        ("Flags", ctypes.c_uint),
    ]


def dxgi_adapters():
    """Enumerate hardware graphics adapters (dxgi.dll, built into Windows): [{name, vendor, deviceId, dedicatedMB, sharedMB}].
    Used only for GPU names / iGPU-vs-dGPU detection; returns [] on failure."""
    out = []
    seen = set()
    try:
        dxgi = ctypes.WinDLL("dxgi")
        iid = _GUID(0x770aae78, 0xf26f, 0x4dba,
                    (ctypes.c_ubyte * 8)(0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87))
        factory = ctypes.c_void_p()
        dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_long
        if dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) != 0 or not factory.value:
            return out
        vtbl = ctypes.cast(ctypes.cast(factory, ctypes.POINTER(ctypes.c_void_p))[0],
                           ctypes.POINTER(ctypes.c_void_p))
        enum_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_uint,
                                     ctypes.POINTER(ctypes.c_void_p))(vtbl[12])  # IDXGIFactory1::EnumAdapters1
        for i in range(8):
            ad = ctypes.c_void_p()
            if enum_fn(factory, i, ctypes.byref(ad)) != 0 or not ad.value:
                break
            try:
                avt = ctypes.cast(ctypes.cast(ad, ctypes.POINTER(ctypes.c_void_p))[0],
                                  ctypes.POINTER(ctypes.c_void_p))
                get_desc = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                                              ctypes.POINTER(_DXGI_ADAPTER_DESC1))(avt[10])  # GetDesc1
                release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(avt[2])
                desc = _DXGI_ADAPTER_DESC1()
                if get_desc(ad, ctypes.byref(desc)) == 0 and not (desc.Flags & 2):
                    key = (desc.Description.strip(), int(desc.VendorId), int(desc.DeviceId),
                           int(desc.DedicatedVideoMemory))
                    if key not in seen:
                        seen.add(key)
                        out.append({
                            "name": (desc.Description or "").strip(),
                            "vendor": int(desc.VendorId),
                            "deviceId": int(desc.DeviceId),
                            "dedicatedMB": desc.DedicatedVideoMemory / (1024.0 ** 2),
                            "sharedMB": desc.SharedSystemMemory / (1024.0 ** 2),
                        })
                release(ad)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    return out


class AdlGpu:
    """AMD GPU: temperature (both iGPU / dGPU); dGPU additionally reads power and fan; core clock read on both, VRAM clock on dGPU only.

    Adapter selection does not rely on the ADLAdapterInfo struct layout: sizeof(ADLAdapterInfo) differs
    between driver versions and a hard-coded iSize can make AdapterInfo_Get fail outright (old drivers / RX 500 series).
    Instead it probes temperature on each adapter 0..N-1 and picks the first index returning a sane temperature;
    the GPU name comes from AdapterInfo when available, otherwise DXGI description fallback.
    Temperature attempts: ADL2_OverdriveN_Temperature_Get → Overdrive5 Temperature → PMLog TEMP_EDGE.
    Clocks: PMLog GFXCLK/MEMCLK (MHz) first → OverdriveN PerformanceStatus → Overdrive5 CurrentActivity
    (the latter two in 10 kHz); iGPU uses PMLog GFXCLK only and never reads a VRAM clock.
    """
    MALLOC_CB = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_int)
    ADAPTER_INFO_SIZE = 2080  # ADLAdapterInfo (ADL_MAX_PATH=256), used for names; failure does not affect adapter selection

    # ADL PMLog sensor IDs (adl_defines.h: ADLSensorType)
    S_TEMP_EDGE = 8
    S_FAN_RPM = 14
    S_FAN_PCT = 15
    S_ASIC_POWER = 23   # dGPU board (ASIC) power
    S_GFX_POWER = 30    # dGPU core (GFX) power; untrusted unless declared supported
    S_GFXCLK = 1        # PMLog: core clock (MHz)
    S_MEMCLK = 2        # PMLog: VRAM clock (MHz, actual clock, not data rate)

    # Sane clock range (MHz): filter driver zeros / outliers
    CLK_RANGE = (30, 10000)
    MCLK_RANGE = (100, 30000)

    def __init__(self):
        self.ok = False
        self.dll = None
        self.ctx = ctypes.c_void_p()
        self.adapter = None
        self.adapter_count = 0
        self.gpu_name = None
        self.last_error = None
        self.pmlog_error = None
        self.integrated = None       # True=iGPU (APU), False=dGPU, None=unknown
        self.power_supported = False
        self.power_source = None
        self.temp_method = None      # 'odn' | 'od5' | 'pmlog' | None
        self._temp_order = []
        self._pmlog = False
        self._query_fn = None
        self._odn = None
        self._od5 = None
        self._odn_perf = None
        self._od5_act = None
        self.clock_source = None      # Last clock source (PMLog / OverdriveN / Overdrive5)
        self._names = {}
        self._vendors = {}
        self._keep = []
        try:
            self.dll = ctypes.CDLL("atiadlxx.dll")
        except OSError as e:
            self.last_error = "atiadlxx.dll 加载失败: %s" % e
            return
        try:
            cb = self.MALLOC_CB(self._malloc)
            self.dll.ADL2_Main_Control_Create.argtypes = [self.MALLOC_CB, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
            self.dll.ADL2_Adapter_NumberOfAdapters_Get.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
            n = 0
            rc_last = None
            # enumConnectedAdapters=1 lists only adapters with a display attached (may be 0 headless/remote); retry with 0 if failed or empty
            for connected in (1, 0):
                ctx = ctypes.c_void_p()
                rc = self.dll.ADL2_Main_Control_Create(cb, connected, ctypes.byref(ctx))
                rc_last = rc
                if rc != 0 or not ctx.value:
                    continue
                num = ctypes.c_int(0)
                if self.dll.ADL2_Adapter_NumberOfAdapters_Get(ctx, ctypes.byref(num)) == 0 and num.value > 0:
                    self.ctx, n = ctx, min(num.value, 16)
                    break
                self._destroy_ctx(ctx)
            if not n:
                self.last_error = "ADL 未发现显卡适配器（Main_Control_Create rc=%s）" % rc_last
                return
            self.adapter_count = n
            self._read_names(n)
            self._bind_temp()
            self._bind_clocks()
            picked = None
            tried = []
            for i in range(n):
                t = self._odn_temp(i)
                m = "odn"
                if t is None:
                    t = self._od5_temp(i)
                    m = "od5"
                tried.append("%s:%s" % (self._names.get(i) or ("#%d" % i), "ok" if t is not None else "no"))
                if t is not None:
                    picked = i
                    self.temp_method = m
                    break
            if picked is None:
                amd_ids = [i for i in range(n) if self._is_amd(i)]
                picked = (amd_ids or [0])[0]
            self.adapter = picked
            self.gpu_name = self._names.get(picked) or self._dxgi_name()
            self._init_pmlog()
            if self.temp_method == "odn":
                self._temp_order = ["odn", "pmlog", "od5"]
            elif self.temp_method == "od5":
                self._temp_order = ["od5", "odn", "pmlog"]
            else:
                self._temp_order = ["odn", "od5", "pmlog"]
            if self.read_temp() is None:
                self.temp_method = None
                self.last_error = "ADL 已识别适配器（%s），但温度读取失败（%s）" % (
                    self.gpu_name or ("#%d" % picked), " / ".join(tried) or "无可用温度接口")
            self.ok = True
        except Exception as e:  # noqa: BLE001
            self.last_error = "ADL 初始化异常: %s" % e
            self.ok = False

    def _destroy_ctx(self, ctx):
        try:
            fn = getattr(self.dll, "ADL2_Main_Control_Destroy", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_void_p]
                fn(ctx)
        except Exception:  # noqa: BLE001
            pass

    def _is_amd(self, i):
        if self._vendors.get(i) == 0x1002:
            return True
        name = self._names.get(i) or ""
        return bool(re.search(r"radeon|amd", name, re.I))

    def _read_names(self, n):
        """Read adapter name / vendor (leave empty on failure; DXGI supplies the name later)."""
        try:
            size = self.ADAPTER_INFO_SIZE
            buf = ctypes.create_string_buffer(size * n)
            ctypes.c_int.from_buffer(buf, 0).value = size
            self.dll.ADL2_Adapter_AdapterInfo_Get.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
            if self.dll.ADL2_Adapter_AdapterInfo_Get(self.ctx, buf, size * n) != 0:
                return
            for i in range(n):
                b = bytes(buf[i * size:(i + 1) * size])
                vendor = struct.unpack_from("<i", b, 276)[0]
                name = b[280:536].split(b"\0", 1)[0].decode("latin-1", "replace").strip()
                self._vendors[i] = vendor
                if name:
                    self._names[i] = name
        except Exception:  # noqa: BLE001
            pass

    def _dxgi_name(self):
        ads = dxgi_adapters()
        if not ads:
            return None
        amd = [a for a in ads if a["vendor"] == 0x1002]
        pool = amd or ads
        best = max(pool, key=lambda a: a["dedicatedMB"] + a["sharedMB"] / 8.0)
        return best["name"] or None

    def _bind_temp(self):
        d = self.dll
        f = getattr(d, "ADL2_OverdriveN_Temperature_Get", None)
        if f is not None:
            f.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            f.restype = ctypes.c_int
            self._odn = f
        for name in ("ADL2_Overdrive5_Temperature_Get", "ADL_Overdrive5_Temperature_Get"):
            f = getattr(d, name, None)
            if f is None:
                continue
            if name.startswith("ADL2"):
                f.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
                self._od5 = ("ctx", f)
            else:
                f.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
                self._od5 = ("legacy", f)
            f.restype = ctypes.c_int
            break

    def _odn_temp(self, i):
        fn = self._odn
        if fn is None:
            return None
        t = ctypes.c_int(0)
        try:
            if fn(self.ctx, i, 0, ctypes.byref(t)) != 0:
                return None
        except Exception:  # noqa: BLE001
            return None
        val = t.value / 1000.0
        return val if 5.0 < val < 150.0 else None

    def _od5_temp(self, i):
        if not self._od5:
            return None
        kind, fn = self._od5
        buf = (ctypes.c_int * 2)(8, 0)  # ADLTemperature { iSize, iTemperature (millidegrees Celsius) }
        try:
            rc = fn(self.ctx, i, 0, buf) if kind == "ctx" else fn(i, 0, buf)
        except Exception:  # noqa: BLE001
            return None
        if rc != 0:
            return None
        val = buf[1] / 1000.0
        return val if 5.0 < val < 150.0 else None

    def _bind_clocks(self):
        d = self.dll
        f = getattr(d, "ADL2_OverdriveN_PerformanceStatus_Get", None)
        if f is not None:
            f.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_AdlOdnPerf)]
            f.restype = ctypes.c_int
            self._odn_perf = f
        f = getattr(d, "ADL2_Overdrive5_CurrentActivity_Get", None)
        if f is not None:
            f.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            f.restype = ctypes.c_int
            self._od5_act = f

    def _pmlog_clocks(self, pm):
        """PMLog sensors 1=GFXCLK, 2=MEMCLK (MHz); iGPU does not read a VRAM clock (shared system memory)."""
        if not pm:
            return None, None
        def pick(sid, rng):
            st, v = pm[sid]
            return float(v) if st and rng[0] <= v <= rng[1] else None
        core = pick(self.S_GFXCLK, self.CLK_RANGE)
        mem = None if self.integrated else pick(self.S_MEMCLK, self.MCLK_RANGE)
        return core, mem

    def _odn_clocks(self):
        # iGPU skips OverdriveN: APU drivers often return a fixed minimum core clock; use PMLog GFXCLK only
        fn = self._odn_perf
        if fn is None or self.adapter is None or self.integrated is True:
            return None, None
        try:
            p = _AdlOdnPerf()
            if fn(self.ctx, self.adapter, ctypes.byref(p)) != 0:
                return None, None
            core, mem = p.iCoreClock / 100.0, p.iMemoryClock / 100.0
        except Exception:  # noqa: BLE001
            return None, None
        core = core if self.CLK_RANGE[0] <= core <= self.CLK_RANGE[1] else None
        if self.integrated or not (self.MCLK_RANGE[0] <= mem <= self.MCLK_RANGE[1]):
            mem = None
        return core, mem

    def _od5_clocks(self):
        """ADLPMActivity: iSize, iEngineClock, iMemoryClock (10 kHz units); tolerates different driver struct sizes."""
        fn = self._od5_act
        if fn is None or self.adapter is None or self.integrated is True:
            return None, None
        core = mem = None
        for size in (68, 64, 36):
            buf = (ctypes.c_int * 32)()
            buf[0] = size
            try:
                if fn(self.ctx, self.adapter, buf) != 0:
                    continue
            except Exception:  # noqa: BLE001
                return None, None
            c, m = buf[1] / 100.0, buf[2] / 100.0
            if self.CLK_RANGE[0] <= c <= self.CLK_RANGE[1]:
                core = c
            if not self.integrated and self.MCLK_RANGE[0] <= m <= self.MCLK_RANGE[1]:
                mem = m
            if core is not None or mem is not None:
                break
        return core, mem

    def _pmlog_temp(self):
        pm = self._pmlog_read()
        if pm is None:
            return None
        st, v = pm[self.S_TEMP_EDGE]
        if st and 5 < v < 150:
            return float(v)
        return None

    def _init_pmlog(self):
        """Query the official PMLog support bitmap, decide iGPU / dGPU and whether to read power."""
        try:
            fn = getattr(self.dll, "ADL2_New_QueryPMLogData_Get", None)
            if fn is None:
                raise RuntimeError("atiadlxx.dll 无 ADL2_New_QueryPMLogData_Get")
            fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_AdlPmlogData)]
            fn.restype = ctypes.c_int
            self._query_fn = fn
            name = self.gpu_name or ""
            apu_name = bool(APU_NAME_RE.search(name))
            bits = None
            sup = getattr(self.dll, "ADL2_Adapter_PMLog_Support_Get", None)
            if sup is not None:
                sup.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_AdlPmlogSupport)]
                info = _AdlPmlogSupport()
                if sup(self.ctx, self.adapter, ctypes.byref(info)) == 0:
                    bits = [i for i in range(256) if info.sensors[i]]
            has_power = False
            if bits is not None:
                has_power = (self.S_ASIC_POWER in bits) or (self.S_GFX_POWER in bits)
                # iGPU: official support bitmap has no power entry, or the name marks an iGPU (e.g. Raphael bitmap includes 30 but readings bounce)
                self.power_supported = bool(has_power and not apu_name)
            else:
                self.power_supported = bool(not apu_name and DGPU_NAME_RE.search(name))
            if apu_name:
                self.integrated = True
            elif bits is not None:
                self.integrated = False if has_power else None
            else:
                self.integrated = False if DGPU_NAME_RE.search(name) else None
            self._pmlog = True
        except Exception as e:  # noqa: BLE001
            self.pmlog_error = str(e)
            self._pmlog = False

    def _malloc(self, size):
        b = ctypes.create_string_buffer(size + 16)
        self._keep.append(b)
        return ctypes.addressof(b)

    def _pmlog_read(self):
        if not self._pmlog or self._query_fn is None:
            return None
        try:
            data = _AdlPmlogData()
            data.size = ctypes.sizeof(_AdlPmlogData)
            if self._query_fn(self.ctx, self.adapter, ctypes.byref(data)) != 0:
                return None
            return [(data.sensors[i].supported, data.sensors[i].value) for i in range(256)]
        except Exception:  # noqa: BLE001
            return None

    def read_temp(self):
        """Return GPU temperature °C, or None on failure. Tries interfaces in _temp_order."""
        if self.adapter is None:
            return None
        for m in (self._temp_order or ["odn", "od5", "pmlog"]):
            try:
                if m == "odn":
                    v = self._odn_temp(self.adapter)
                elif m == "od5":
                    v = self._od5_temp(self.adapter)
                else:
                    v = self._pmlog_temp()
            except Exception:  # noqa: BLE001
                v = None
            if v is not None:
                if self.temp_method is None:
                    self.temp_method = m
                return v
        return None

    def read(self):
        """Take one sample and return {temp, power, fanRpm, fanPct, clockMhz, memClockMhz, clockSource}.

        iGPU power and memClockMhz are always None (no independent power / shared system memory).
        """
        out = {"temp": None, "power": None, "fanRpm": None, "fanPct": None,
               "clockMhz": None, "memClockMhz": None, "clockSource": None}
        if not self.ok:
            return out
        out["temp"] = self.read_temp()
        pm = self._pmlog_read()
        if pm is not None:
            def val(sid):
                st, v = pm[sid]
                return v if st else None
            if self.power_supported:
                # dGPU prefers board ASIC_POWER, then GFX_POWER; only accept sane ranges to avoid outliers
                for sid, label in ((self.S_ASIC_POWER, "ASIC_POWER"),
                                   (self.S_GFX_POWER, "GFX_POWER")):
                    v = val(sid)
                    if v is not None and 0 <= v <= 2000:
                        out["power"] = float(v)
                        self.power_source = label
                        break
            rpm = val(self.S_FAN_RPM)
            if rpm is not None and rpm > 0:
                out["fanRpm"] = float(rpm)
            pct = val(self.S_FAN_PCT)
            if pct is not None and 0 <= pct <= 100:
                out["fanPct"] = float(pct)
        # Clocks: PMLog (MHz) → OverdriveN → Overdrive5; dGPU reads both, iGPU reads core clock only
        core = mem = None
        core_src = mem_src = None
        if pm is not None:
            c0, m0 = self._pmlog_clocks(pm)
            if c0 is not None:
                core, core_src = c0, "AMD ADL PMLog"
            if m0 is not None:
                mem, mem_src = m0, "AMD ADL PMLog"
        if core is None or (mem is None and not self.integrated):
            c1, m1 = self._odn_clocks()
            if core is None and c1 is not None:
                core, core_src = c1, "AMD ADL OverdriveN"
            if mem is None and m1 is not None:
                mem, mem_src = m1, "AMD ADL OverdriveN"
        if core is None or (mem is None and not self.integrated):
            c2, m2 = self._od5_clocks()
            if core is None and c2 is not None:
                core, core_src = c2, "AMD ADL Overdrive5"
            if mem is None and m2 is not None:
                mem, mem_src = m2, "AMD ADL Overdrive5"
        out["clockMhz"], out["memClockMhz"] = core, mem
        out["clockSource"] = core_src or mem_src
        self.clock_source = out["clockSource"]
        return out


# Alias for backward compatibility
AdlTemp = AdlGpu


# --------------------------------------------------------------------------
# NVIDIA NVML (nvml.dll shipped with NVIDIA drivers): dGPU temperature / power / fan / utilization / VRAM / core and VRAM clocks
# --------------------------------------------------------------------------
class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMem(ctypes.Structure):
    _fields_ = [("total", ctypes.c_uint64), ("free", ctypes.c_uint64), ("used", ctypes.c_uint64)]


class NvmlGpu:
    NVML_TEMPERATURE_GPU = 0
    NVML_CLOCK_GRAPHICS = 0
    NVML_CLOCK_MEM = 2

    # Sane clock range (MHz): NVML returns the actual memory clock (GDDR6X ~10500; generous upper bound)
    SM_CLK_RANGE = (30, 10000)
    MEM_CLK_RANGE = (100, 30000)

    def __init__(self, dll=None):
        self.ok = False
        self.last_error = None
        self.dll = None
        self.handle = None
        self.name = None
        self.mem_total_mb = None
        if dll is None:
            dll = self._load()
        if dll is None:
            self.last_error = "nvml.dll 未找到（未安装 NVIDIA 驱动）"
            return
        self.dll = dll
        try:
            self._bind()
            rc = self.dll.nvmlInit_v2()
            if rc != 0:
                self.last_error = "nvmlInit_v2 rc=%d%s" % (rc, self._err(rc))
                return
            count = ctypes.c_uint(0)
            rc = self.dll.nvmlDeviceGetCount_v2(ctypes.byref(count))
            if rc != 0 or count.value <= 0:
                self.last_error = "NVML 未发现设备"
                return
            first = None
            for i in range(min(count.value, 8)):
                h = ctypes.c_void_p()
                if self.dll.nvmlDeviceGetHandleByIndex_v2(i, ctypes.byref(h)) != 0:
                    continue
                name = self._name(h)
                if first is None:
                    first = (h, name)
                pw = ctypes.c_uint(0)
                if self.dll.nvmlDeviceGetPowerUsage(h, ctypes.byref(pw)) == 0:
                    self.handle, self.name = h, name
                    break
            if self.handle is None and first is not None:
                self.handle, self.name = first
            if self.handle is None:
                self.last_error = "NVML 无法打开任何设备"
                return
            mem = _NvmlMem()
            if self.dll.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(mem)) == 0 and mem.total:
                self.mem_total_mb = mem.total / (1024.0 ** 2)
            self.ok = True
        except Exception as e:  # noqa: BLE001
            self.last_error = "NVML 初始化异常: %s" % e
            self.ok = False

    @staticmethod
    def _load():
        cands = ["nvml.dll"]
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        sysroot = os.environ.get("SystemRoot", r"C:\Windows")
        cands.append(os.path.join(pf, "NVIDIA Corporation", "NVSMI", "nvml.dll"))
        cands.append(os.path.join(sysroot, "System32", "nvml.dll"))
        for c in cands:
            try:
                return ctypes.CDLL(c)
            except OSError:
                continue
        return None

    def _bind(self):
        d = self.dll
        void_p = ctypes.c_void_p
        uint_p = ctypes.POINTER(ctypes.c_uint)
        sig = {
            "nvmlInit_v2": ([], ctypes.c_int),
            "nvmlShutdown": ([], ctypes.c_int),
            "nvmlErrorString": ([ctypes.c_int], ctypes.c_char_p),
            "nvmlDeviceGetCount_v2": ([uint_p], ctypes.c_int),
            "nvmlDeviceGetHandleByIndex_v2": ([ctypes.c_uint, ctypes.POINTER(void_p)], ctypes.c_int),
            "nvmlDeviceGetName": ([void_p, ctypes.c_void_p, ctypes.c_uint], ctypes.c_int),
            "nvmlDeviceGetTemperature": ([void_p, ctypes.c_int, uint_p], ctypes.c_int),
            "nvmlDeviceGetPowerUsage": ([void_p, uint_p], ctypes.c_int),
            "nvmlDeviceGetFanSpeed": ([void_p, uint_p], ctypes.c_int),
            "nvmlDeviceGetUtilizationRates": ([void_p, ctypes.POINTER(_NvmlUtil)], ctypes.c_int),
            "nvmlDeviceGetMemoryInfo": ([void_p, ctypes.POINTER(_NvmlMem)], ctypes.c_int),
            "nvmlDeviceGetClockInfo": ([void_p, ctypes.c_int, uint_p], ctypes.c_int),
        }
        for fn, (args, res) in sig.items():
            f = getattr(d, fn, None)
            if f is None:
                raise RuntimeError("nvml.dll 缺少 %s" % fn)
            f.argtypes = args
            f.restype = res

    def _err(self, rc):
        try:
            s = self.dll.nvmlErrorString(rc)
            return (" (%s)" % s.decode("latin-1", "replace")) if s else ""
        except Exception:  # noqa: BLE001
            return ""

    def _name(self, handle):
        buf = ctypes.create_string_buffer(256)
        try:
            if self.dll.nvmlDeviceGetName(handle, buf, 256) == 0:
                return buf.value.decode("utf-8", "replace").strip() or None
        except Exception:  # noqa: BLE001
            pass
        return None

    def read(self):
        out = {"temp": None, "power": None, "fanPct": None, "fanRpm": None,
               "load": None, "memUtil": None, "memUsedMB": None, "memTotalMB": self.mem_total_mb,
               "clockMhz": None, "memClockMhz": None}
        if not self.ok or self.handle is None:
            return out
        d, h = self.dll, self.handle
        t = ctypes.c_uint(0)
        if d.nvmlDeviceGetTemperature(h, self.NVML_TEMPERATURE_GPU, ctypes.byref(t)) == 0 and 0 < t.value < 150:
            out["temp"] = float(t.value)
        p = ctypes.c_uint(0)
        if d.nvmlDeviceGetPowerUsage(h, ctypes.byref(p)) == 0 and p.value <= 2000000:
            out["power"] = p.value / 1000.0          # mW -> W
        f = ctypes.c_uint(0)
        if d.nvmlDeviceGetFanSpeed(h, ctypes.byref(f)) == 0 and f.value <= 100:
            out["fanPct"] = float(f.value)
        u = _NvmlUtil()
        if d.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u)) == 0:
            out["load"] = float(u.gpu)
            out["memUtil"] = float(u.memory)
        m = _NvmlMem()
        if d.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m)) == 0 and m.total:
            out["memTotalMB"] = m.total / (1024.0 ** 2)
            out["memUsedMB"] = m.used / (1024.0 ** 2)
        c = ctypes.c_uint(0)
        if d.nvmlDeviceGetClockInfo(h, self.NVML_CLOCK_GRAPHICS, ctypes.byref(c)) == 0 \
                and self.SM_CLK_RANGE[0] <= c.value <= self.SM_CLK_RANGE[1]:
            out["clockMhz"] = float(c.value)
        c2 = ctypes.c_uint(0)
        if d.nvmlDeviceGetClockInfo(h, self.NVML_CLOCK_MEM, ctypes.byref(c2)) == 0 \
                and self.MEM_CLK_RANGE[0] <= c2.value <= self.MEM_CLK_RANGE[1]:
            out["memClockMhz"] = float(c2.value)
        return out


# --------------------------------------------------------------------------
# Unified GPU entry: NVIDIA NVML first (dGPU), then AMD ADL (dGPU / iGPU)
# --------------------------------------------------------------------------
class GpuSensors:
    def __init__(self):
        self.nvml = NvmlGpu()
        self.adl = AdlGpu()
        if self.nvml.ok:
            self.provider = "nvidia"
        elif self.adl.ok:
            self.provider = "amd"
        else:
            self.provider = None

    def sample(self):
        out = {"provider": self.provider, "name": None, "integrated": None,
               "temp": None, "power": None, "powerSource": None,
               "fanRpm": None, "fanPct": None, "load": None, "memUsedMB": None, "memTotalMB": None,
               "clockMhz": None, "memClockMhz": None, "clockSource": None}
        if self.provider == "nvidia":
            r = self.nvml.read()
            out.update(temp=r["temp"], power=r["power"], fanPct=r["fanPct"],
                       load=r["load"], memUsedMB=r["memUsedMB"], memTotalMB=r["memTotalMB"],
                       clockMhz=r.get("clockMhz"), memClockMhz=r.get("memClockMhz"))
            out["name"] = self.nvml.name
            out["integrated"] = False
            out["powerSource"] = "NVIDIA NVML" if r["power"] is not None else None
            if out["clockMhz"] is not None or out["memClockMhz"] is not None:
                out["clockSource"] = "NVIDIA NVML"
        elif self.provider == "amd":
            r = self.adl.read()
            out.update(temp=r["temp"], power=r["power"], fanRpm=r["fanRpm"], fanPct=r["fanPct"])
            out["name"] = self.adl.gpu_name
            out["integrated"] = self.adl.integrated
            if r["power"] is not None and self.adl.power_source:
                out["powerSource"] = "AMD ADL PMLog · " + self.adl.power_source
            out["clockMhz"] = r.get("clockMhz")
            out["memClockMhz"] = None if out["integrated"] is True else r.get("memClockMhz")
            csrc = r.get("clockSource") or (getattr(self.adl, "clock_source", None) if out["clockMhz"] is not None
                                            else None)
            out["clockSource"] = csrc if (out["clockMhz"] is not None or out["memClockMhz"] is not None) else None
        return out

    def info(self):
        labels = {"nvidia": "NVIDIA NVML", "amd": "AMD ADL"}
        if self.provider == "nvidia":
            name, integrated, power_ok = self.nvml.name, False, True
        elif self.provider == "amd":
            name, integrated = self.adl.gpu_name, self.adl.integrated
            power_ok = bool(self.adl.power_supported)
        else:
            name, integrated, power_ok = None, None, False
        return {
            "ok": self.provider is not None,
            "provider": self.provider,
            "label": labels.get(self.provider),
            "name": name,
            "integrated": integrated,
            "powerSupported": power_ok,
            "nvml": {"ok": self.nvml.ok, "gpu": self.nvml.name, "error": self.nvml.last_error},
            "adl": {"ok": self.adl.ok, "adapter": self.adl.adapter, "gpu": self.adl.gpu_name,
                    "integrated": self.adl.integrated, "powerSupported": self.adl.power_supported,
                    "adapterCount": getattr(self.adl, "adapter_count", None),
                    "tempMethod": getattr(self.adl, "temp_method", None),
                    "error": self.adl.last_error, "pmlogError": self.adl.pmlog_error},
        }


# --------------------------------------------------------------------------
# PawnIO error classification: distinguish driver missing / not elevated / module load failure for accurate UI reasons
# --------------------------------------------------------------------------
def classify_pawnio_error(e):
    """Classify PawnIO initialization errors as no_driver / not_admin / module / other."""
    code = getattr(e, "code", None)
    msg = str(e)
    if code in (2, 3):
        return "no_driver"
    if code == 5:
        return "not_admin"
    if code in (126, 127) or "load module" in msg or "缺少模块" in msg:
        return "module"
    return "other"


def describe_pawnio_reason(reason):
    return {
        "no_driver": "内核驱动未安装",
        "not_admin": "未以管理员权限运行",
        "module": "内核驱动加载失败",
    }.get(reason, "CPU 温度读取不可用")


# --------------------------------------------------------------------------
# CPU temperature / package power (PawnIO + AMDFamily17, requires admin)
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Measured BCLK (RDTSC-measured TSC frequency ÷ nominal P0 frequency × 100)
# Spread spectrum pulls the nominal 100 MHz BCLK to around 99.5; memory controller clock = memory ratio × measured BCLK,
# which yields real values like 1592.2 MHz matching CPU-Z DRAM Frequency / Mem Controller Freq.
# --------------------------------------------------------------------------
_RDTSC_FN = None
_RDTSC_TRIED = False


def _rdtsc_fn():
    global _RDTSC_FN, _RDTSC_TRIED
    if _RDTSC_TRIED:
        return _RDTSC_FN
    _RDTSC_TRIED = True
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.VirtualAlloc.restype = ctypes.c_void_p
        k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
        buf = k32.VirtualAlloc(None, 64, 0x3000, 0x40)       # MEM_COMMIT|MEM_RESERVE, PAGE_EXECUTE_READWRITE
        if not buf:
            return None
        # rdtsc; shl rdx, 32; or rax, rdx; ret   → uint64 TSC
        code = bytes.fromhex("0f3148c1e2204809d0c3")
        ctypes.memmove(buf, code, len(code))
        _RDTSC_FN = ctypes.CFUNCTYPE(ctypes.c_uint64)(buf)
    except Exception:  # noqa: BLE001
        _RDTSC_FN = None
    return _RDTSC_FN


def measure_tsc_mhz(duration=0.25, samples=3):
    """Measure TSC frequency (MHz) via RDTSC against the high-resolution timer (QPC); TSC runs at nominal P0 clock and the deviation is BCLK spread."""
    fn = _rdtsc_fn()
    if fn is None:
        return None
    vals = []
    for _ in range(max(1, samples)):
        try:
            t0 = time.perf_counter()
            c0 = fn()
            time.sleep(duration)
            c1 = fn()
            t1 = time.perf_counter()
        except Exception:  # noqa: BLE001
            return None
        dt = t1 - t0
        if dt > 0.01 and c1 > c0:
            vals.append((c1 - c0) / dt / 1e6)
    if not vals:
        return None
    vals.sort()
    return vals[len(vals) // 2]


class PawnIoCpu:
    """SMN 0x59800 -> temperature; MSR 0xC001029B energy counter delta -> package power."""

    SMN_TEMP = 0x00059800
    SMN_MEM_RATIO = 0x00050200          # Memory clock ratio for UMC channel 0 (channel n offset n << 20)
    MEM_CH_OFFSETS = (0x000000, 0x100000, 0x200000, 0x300000)
    MEM_BCLK_MHZ = 100.0                # Nominal fallback only when measurement fails
    MSR_UNIT = 0xC0010299
    MSR_ENERGY = 0xC001029B
    MSR_PSTATE0 = 0xC0010064            # PStateDef0: nominal P0 frequency = CpuFid/CpuDfsId × 200 MHz
    MSR_PSTATE_STATUS = 0xC0010293      # CurCpuFid[7:0] / CurCpuDfsId[13:8]: current multiplier

    def __init__(self):
        self.ok = False
        self.last_error = None
        self.error_code = None
        self.reason = None
        self.temp = None
        self.power = None
        self.bclk_mhz = 100.0
        self.tsc_mhz = None
        self.p0_mhz = None
        self._dev = None
        self._esu = None
        self._e_prev = None
        self._t_prev = None
        mod = os.path.join(BASE_DIR, "vendor", "pawnio", "modules", "AMDFamily17.bin")
        try:
            from pawnio_client import PawnIO
            if not os.path.isfile(mod):
                raise RuntimeError("缺少模块 %s" % mod)
            self._dev = PawnIO(mod)
            unit = self._dev.execute("ioctl_read_msr", [self.MSR_UNIT], 1)[0]
            self._esu = (unit >> 8) & 0x1F
            self._read_temp()            # Initial probe to confirm the module works
            self.ok = True
            self._measure_bclk()
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            self.error_code = getattr(e, "code", None)
            self.reason = classify_pawnio_error(e)
            self._close()

    def _measure_bclk(self):
        """Measured BCLK: P0 (MSR 0xC0010064) gives the nominal clock at 100 MHz BCLK; the ratio of measured TSC frequency to it is the real BCLK."""
        try:
            raw = self._dev.execute("ioctl_read_msr", [self.MSR_PSTATE0], 1)[0]
            if not ((raw >> 63) & 1):
                return
            fid, did = raw & 0xFF, (raw >> 8) & 0x3F
            if not fid or not did:
                return
            p0 = 200.0 * fid / did
            if not 500.0 <= p0 <= 7000.0:
                return                                 # Different bit layout on Zen 4/5; formula not applicable → keep 100 MHz fallback
            self.p0_mhz = p0
            tsc = measure_tsc_mhz()
            if tsc:
                b = tsc / p0 * 100.0
                if 90.0 <= b <= 110.0:
                    self.bclk_mhz = b
                    self.tsc_mhz = tsc
        except Exception:  # noqa: BLE001
            pass

    def _close(self):
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
        self.ok = False

    def _read_temp(self):
        raw = self._dev.execute("ioctl_read_smn", [self.SMN_TEMP], 1)[0] & 0xFFFFFFFF
        val = ((raw >> 21) & 0x7FF) * 0.125
        if (raw & 0x80000) != 0 or (raw & 0x30000) == 0x30000:
            val -= 49.0
        return val if 5.0 < val < 150.0 else None

    def read_memory_clock(self, ddr5=False):
        """Memory controller clock (UCLK/MCLK, same source as CPU-Z DRAM Frequency / Mem Controller Freq.).

        Ratio from UMC SMN 0x50200 (DDR4: bits[6:0]/3; DDR5: bits[15:0]/100; channel n offset n<<20),
        multiplied by measured BCLK (TSC frequency ÷ nominal P0 frequency × 100, including spread-spectrum such as 99.51 MHz),
        giving real clocks like 1592.2 MHz. Returns mclkMhz / dataRateMts (MCLK×2) / bclkMhz / smn.
        """
        if not self.ok or self._dev is None:
            return None
        bclk = getattr(self, "bclk_mhz", None) or self.MEM_BCLK_MHZ
        lo, hi = (400.0, 8000.0) if ddr5 else (200.0, 4000.0)
        for off in self.MEM_CH_OFFSETS:
            try:
                addr = off | self.SMN_MEM_RATIO
                raw = self._dev.execute("ioctl_read_smn", [addr], 1)[0] & 0xFFFFFFFF
            except Exception:  # noqa: BLE001
                continue
            ratio = ((raw & 0xFFFF) / 100.0) if ddr5 else ((raw & 0x7F) / 3.0)
            mclk = ratio * bclk
            if lo <= mclk <= hi:
                m = round(mclk, 1)
                return {"mclkMhz": m, "dataRateMts": int(round(mclk * 2)), "bclkMhz": round(bclk, 2),
                        "smn": "0x%06X" % addr}
        return None

    def read_core_freq(self):
        """CPU current frequency (CPU-Z Core Speed basis): current PState multiplier (MSR 0xC0010293) × measured BCLK."""
        if not self.ok or self._dev is None:
            return None
        try:
            raw = self._dev.execute("ioctl_read_msr", [self.MSR_PSTATE_STATUS], 1)[0] & 0xFFFFFFFF
        except Exception:  # noqa: BLE001
            return None
        fid, did = raw & 0xFF, (raw >> 8) & 0x3F
        if not fid or not did:
            return None
        mult = fid / did * 2.0
        mhz = mult * (getattr(self, "bclk_mhz", None) or self.MEM_BCLK_MHZ)
        if not 200.0 <= mhz <= 8000.0:
            return None
        return {"mhz": mhz, "mult": mult, "fid": fid, "did": did}

    def sample(self):
        """Called once per sampling cycle; updates temp / power and returns (temp, power)."""
        if not self.ok or self._dev is None:
            return None, None
        try:
            t = self._read_temp()
            self.temp = _round(t, 1) if t is not None else None
            e = self._dev.execute("ioctl_read_msr", [self.MSR_ENERGY], 1)[0] & 0xFFFFFFFF
            now = time.monotonic()
            if self._e_prev is not None and now > self._t_prev:
                de = e - self._e_prev
                if de < 0:
                    de += 0x100000000
                dt = now - self._t_prev
                watts = de * (2.0 ** -self._esu) / dt
                if 0.0 <= watts < 500.0:
                    self.power = _round(watts, 1)
            self._e_prev, self._t_prev = e, now
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            self.temp = None
            self.power = None
            self._close()
        return self.temp, self.power


# --------------------------------------------------------------------------
# Intel CPU temperature / package power (PawnIO + IntelMSR, requires admin)
# Temperature: MSR 0x1B1 (IA32_PACKAGE_THERM_STATUS) bits 22:16 digital readout; TjMax from 0x1A2 bits 23:16
# Power: MSR 0x611 (RAPL PKG energy counter) delta / 2^ESU, ESU from 0x606 bits 12:8
# --------------------------------------------------------------------------
class PawnIoIntelCpu:
    kind = "intel"
    MSR_TEMP_TARGET = 0x1A2
    MSR_PKG_THERM = 0x1B1
    MSR_RAPL_UNIT = 0x606
    MSR_PKG_ENERGY = 0x611

    def __init__(self):
        self.ok = False
        self.last_error = None
        self.error_code = None
        self.reason = None
        self.temp = None
        self.power = None
        self._dev = None
        self._esu = None
        self._tjmax = 100
        self._e_prev = None
        self._t_prev = None
        mod = os.path.join(BASE_DIR, "vendor", "pawnio", "modules", "IntelMSR.bin")
        try:
            from pawnio_client import PawnIO
            if not os.path.isfile(mod):
                raise RuntimeError("缺少模块 %s" % mod)
            self._dev = PawnIO(mod)
            try:
                unit = self._dev.execute("ioctl_read_msr", [self.MSR_RAPL_UNIT], 1)[0]
                self._esu = (unit >> 8) & 0x1F
            except Exception:  # noqa: BLE001
                self._esu = None
            try:
                tgt = self._dev.execute("ioctl_read_msr", [self.MSR_TEMP_TARGET], 1)[0]
                tjm = (tgt >> 16) & 0xFF
                if 60 <= tjm <= 125:
                    self._tjmax = tjm
            except Exception:  # noqa: BLE001
                pass
            t = self._read_temp()
            if t is None and self._esu is None:
                raise RuntimeError("Intel MSR 读取无响应（模块不适用于本机 CPU）")
            self.temp = t
            self.ok = True
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            self.error_code = getattr(e, "code", None)
            self.reason = classify_pawnio_error(e)
            self._close()

    def _close(self):
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass
        self.ok = False

    def _read_temp(self):
        raw = self._dev.execute("ioctl_read_msr", [self.MSR_PKG_THERM], 1)[0]
        readout = (raw >> 16) & 0x7F
        if readout == 0:
            return None
        val = self._tjmax - readout
        return float(val) if 5.0 < val < 125.0 else None

    def sample(self):
        """Called once per sampling cycle; updates temp / power and returns (temp, power)."""
        if not self.ok or self._dev is None:
            return None, None
        try:
            t = self._read_temp()
            self.temp = _round(t, 1) if t is not None else None
            if self._esu is not None:
                e = self._dev.execute("ioctl_read_msr", [self.MSR_PKG_ENERGY], 1)[0] & 0xFFFFFFFF
                now = time.monotonic()
                if self._e_prev is not None and now > self._t_prev:
                    de = e - self._e_prev
                    if de < 0:
                        de += 0x100000000
                    dt = now - self._t_prev
                    watts = de * (2.0 ** -self._esu) / dt
                    if 0.0 <= watts < 1000.0:
                        self.power = _round(watts, 1)
                self._e_prev, self._t_prev = e, now
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            self.temp = None
            self.power = None
            self._close()
        return self.temp, self.power


def cpu_vendor():
    """Returns 'amd' / 'intel' / raw vendor string / ''."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            raw = str(winreg.QueryValueEx(k, "VendorIdentifier")[0]).strip()
    except Exception:  # noqa: BLE001
        return ""
    low = raw.lower()
    if "amd" in low:
        return "amd"
    if "intel" in low:
        return "intel"
    return raw


def create_cpu_sensor():
    """Pick the PawnIO module by CPU vendor: AMD → AMDFamily17, Intel → IntelMSR."""
    vendor = cpu_vendor()
    if vendor == "intel":
        c = PawnIoIntelCpu()
    elif vendor == "amd":
        c = PawnIoCpu()
        c.kind = "amd"
    else:
        c = PawnIoCpu()
        c.kind = "amd"
        if not c.ok:
            c = PawnIoIntelCpu()
    return c


# --------------------------------------------------------------------------
# CPU fan speed (motherboard Super I/O hardware monitor, PawnIO + LpcIO, requires admin)
# Primary CPU_FAN only (channel 0 on most Super I/O; 0x140 is CPU Fan on NCT668x)
# Nuvoton: NCT6771F/6776F/610XD (16-bit RPM registers), NCT6779D/6791D..6799D/6701D (13-bit count),
# NCT6683D/6686D/6687D (eSIO paged access)
# ITE: IT86xx/IT87xx (16-bit count starting at 0x0D/0x18)
# Laptops / mini PCs use EC with non-standard channels; stay None when unreadable (never fabricate)
# --------------------------------------------------------------------------
class CpuFanSensor:
    CLK_HZ = 1.35e6          # Fan tachometer clock: RPM = CLK_HZ / count

    # Nuvoton: (ID 0x20, revision 0x21) → (model, read profile)
    NUVOTON_EXACT = {
        (0xC7, 0x32): ("NCT6683D", "nct668x"),
        (0xC8, 0x03): ("NCT6791D", "nct679x"),
        (0xC9, 0x11): ("NCT6792D", "nct679x"),
        (0xC9, 0x13): ("NCT6792DA", "nct679x"),
        (0xD1, 0x21): ("NCT6793D", "nct679x"),
        (0xD3, 0x52): ("NCT6795D", "nct679x"),
        (0xD4, 0x23): ("NCT6796D", "nct679x"),
        (0xD4, 0x2A): ("NCT6796DR", "nct679x"),
        (0xD4, 0x51): ("NCT6797D", "nct679x"),
        (0xD4, 0x2B): ("NCT6798D", "nct679x"),
        (0xD4, 0x40): ("NCT6686D", "nct668x"),
        (0xD4, 0x41): ("NCT6686D", "nct668x"),
        (0xD5, 0x92): ("NCT6687D", "nct668x"),
        (0xD8, 0x02): ("NCT6799D", "nct679x"),
        (0xD8, 0x06): ("NCT6701D", "nct679x"),
    }
    NUVOTON_MASK = {        # Low 4 bits of revision vary; match on high 4 bits
        (0xB4, 0x70): ("NCT6771F", "nct6771"),
        (0xC3, 0x30): ("NCT6776F", "nct6776"),
        (0xC4, 0x50): ("NCT610XD", "nct610"),
        (0xC5, 0x60): ("NCT6779D", "nct679x"),
    }
    # ITE chip ID → (model, whether bank 0 must be selected before reading registers)
    ITE_CHIPS = {
        0x8613: ("IT8613E", False), 0x8620: ("IT8620E", False), 0x8625: ("IT8625E", False),
        0x8628: ("IT8628E", False), 0x8631: ("IT8631E", False), 0x8638: ("IT8638E", False),
        0x8655: ("IT8655E", True), 0x8665: ("IT8665E", True), 0x8686: ("IT8686E", False),
        0x8688: ("IT8688E", False), 0x8689: ("IT8689E", True), 0x8695: ("IT87952E", False),
        0x8696: ("IT8696E", True), 0x8716: ("IT8716F", False), 0x8718: ("IT8718F", False),
        0x8720: ("IT8720F", False), 0x8721: ("IT8721F", False), 0x8726: ("IT8726F", False),
        0x8728: ("IT8728F", False), 0x8733: ("IT8792E", False), 0x8771: ("IT8771E", False),
        0x8772: ("IT8772E/F", False), 0x8790: ("IT8790E", False),
    }
    # ITE fan tach registers (low, high): channels 0..2 fixed 16-bit; channels 3/4 enabled by 0x0C bit4/bit5
    ITE_FAN_REGS = ((0x0D, 0x18), (0x0E, 0x19), (0x0F, 0x1A), (0x80, 0x81), (0x82, 0x83))

    def __init__(self, dev=None, dev_factory=None):
        self.ok = False
        self.rpm = None
        self.chip = None
        self.profile = None
        self.bus = None
        self.base = None
        self.slot = 0
        self.channel = 0
        self.source = None
        self.reason = None
        self.last_error = None
        self.units = []
        self.channels = []
        self._zero = False
        try:
            if dev_factory is None:
                if dev is not None:
                    dev_factory = lambda: dev            # noqa: E731
                    slots = (0,)
                else:
                    mod = os.path.join(BASE_DIR, "vendor", "pawnio", "modules", "LpcIO.bin")
                    if not os.path.isfile(mod):
                        raise RuntimeError("缺少模块 %s" % mod)
                    from pawnio_client import PawnIO
                    dev_factory = lambda: PawnIO(mod)    # noqa: E731
                    slots = (0, 1)
            else:
                slots = (0, 1)
            errs = []
            for slot in slots:
                try:
                    unit = self._open_unit(slot, dev_factory)
                except Exception as e:  # noqa: BLE001
                    errs.append(e)
                    unit = None
                if unit is not None:
                    self.units.append(unit)
            if not self.units:
                if errs:
                    raise errs[0]
                self.reason = "no_superio"
                self.last_error = "未检测到兼容的主板 Super I/O"
                return
            self._apply(self.units[0])
            self.ok = True
            self.sample()                                  # Initial sample to confirm readings work
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            self.reason = classify_pawnio_error(e)
            self._close()

    # ---- Low-level port access (LpcIO module functions) ----
    @staticmethod
    def _pio_in(dev, port):
        return dev.execute("ioctl_pio_inb", [port], 1)[0] & 0xFF

    @staticmethod
    def _pio_out(dev, port, val):
        dev.execute("ioctl_pio_outb", [port & 0xFFFF, val & 0xFF], 0)

    @staticmethod
    def _sio_in(dev, reg):
        return dev.execute("ioctl_superio_inb", [reg & 0xFF], 1)[0] & 0xFF

    @staticmethod
    def _sio_out(dev, reg, val):
        dev.execute("ioctl_superio_outb", [reg & 0xFF, val & 0xFF], 0)

    def _read_word(self, dev, reg):
        """16-bit big-endian registers in config space (0x60/0x61 base, 0x20/0x21 chip ID); two matching reads required."""
        a = (self._sio_in(dev, reg) << 8) | self._sio_in(dev, reg + 1)
        time.sleep(0.002)
        b = (self._sio_in(dev, reg) << 8) | self._sio_in(dev, reg + 1)
        return a if a == b else None

    @staticmethod
    def _valid_base(base):
        return bool(base) and base >= 0x100 and (base & 0xF007) == 0

    @classmethod
    def _nuvoton_spec(cls, cid, rev):
        return cls.NUVOTON_EXACT.get((cid, rev)) or cls.NUVOTON_MASK.get((cid, rev & 0xF0))

    @staticmethod
    def _close_dev(dev):
        if dev is not None:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass

    def _open_unit(self, slot, factory):
        """Open one Super I/O at the given config port (slot 0 → 0x2E, slot 1 → 0x4E) with independent handles so each keeps its own BAR permission."""
        dev = factory()
        try:
            dev.execute("ioctl_select_slot", [slot], 0)
            rp = 0x2E if slot == 0 else 0x4E
            found = self._probe_nuvoton(dev, rp) or self._probe_ite(dev, slot, rp)
            if not found:
                self._close_dev(dev)
                return None
            chip, profile, base, ite_bank = found
            unit = {"dev": dev, "slot": slot, "chip": chip, "profile": profile, "base": base,
                    "ite_bank": ite_bank, "idx": None, "data": None, "bank_port": None}
            if profile == "nct668x":                       # eSIO: page/index/data ports = base+4/5/6
                unit["bank_port"], unit["idx"], unit["data"] = base + 4, base + 5, base + 6
                unit["bus"] = "esio"
            else:                                          # bank / ITE index: index=base+5, data=base+6
                unit["idx"], unit["data"] = base + 5, base + 6
                unit["bus"] = "ite" if profile == "ite" else "banked"
            return unit
        except Exception:
            self._close_dev(dev)
            raise

    def _probe_nuvoton(self, dev, rp):
        self._pio_out(dev, rp, 0x87)
        self._pio_out(dev, rp, 0x87)
        try:
            spec = self._nuvoton_spec(self._sio_in(dev, 0x20), self._sio_in(dev, 0x21))
            if not spec:
                return None
            name, profile = spec
            self._sio_out(dev, 0x07, 0x0B)                 # Hardware monitor logical device
            base = self._read_word(dev, 0x60)
            if profile == "nct679x" and base:
                lock = self._sio_in(dev, 0x28)             # Some firmware locks HWM I/O space by default
                if lock & 0x10:
                    self._sio_out(dev, 0x28, lock & ~0x10)
            if not self._valid_base(base):
                return None
            # LpcIO allows only BARs found by find_bars; must be called in config mode with a valid chip ID or runtime HWM port access is denied
            dev.execute("ioctl_find_bars", [], 0)
            return ("Nuvoton " + name, profile, base & 0xFFF8, False)
        finally:
            self._pio_out(dev, rp, 0xAA)

    def _probe_ite(self, dev, slot, rp):
        vp = rp + 1
        # Second chip at 0x4E may be left in config mode by BIOS: read ID directly first, enter config mode if unreadable
        chip_id = ((self._sio_in(dev, 0x20) << 8) | self._sio_in(dev, 0x21)) if slot else 0
        entered = False
        if chip_id not in self.ITE_CHIPS:
            for b in (0x87, 0x01, 0x55, 0xAA if rp == 0x4E else 0x55):
                self._pio_out(dev, rp, b)
            entered = True
            chip_id = (self._sio_in(dev, 0x20) << 8) | self._sio_in(dev, 0x21)
        try:
            spec = self.ITE_CHIPS.get(chip_id)
            if not spec:
                return None
            name, need_bank = spec
            self._sio_out(dev, 0x07, 0x04)                 # Environment Controller logical device
            base = self._read_word(dev, 0x60)
            if not self._valid_base(base):
                return None
            dev.execute("ioctl_find_bars", [], 0)          # Allow the 8-byte HWM I/O windows (base+5/base+6 etc.)
            return ("ITE " + name, "ite", base & 0xFFF8, need_bank)
        finally:
            if entered and rp != 0x4E:                     # Exiting config mode on 0x4E also disables chips behind it; leave it as is
                self._pio_out(dev, rp, 0x02)
                self._pio_out(dev, vp, 0x02)

    # ---- Runtime register reads ----
    def _wf_read(self, unit, addr):
        """Nuvoton banked index read: high byte of the 16-bit flat address is the bank."""
        dev, idx, data = unit["dev"], unit["idx"], unit["data"]
        self._pio_out(dev, idx, 0x4E)
        self._pio_out(dev, data, (addr >> 8) & 0xFF)
        self._pio_out(dev, idx, addr & 0xFF)
        return self._pio_in(dev, data)

    def _esio_read(self, unit, addr):
        """NCT668x eSIO: write page number to page port; write 0xFF to release after reading."""
        dev, bp, idx, data = unit["dev"], unit["bank_port"], unit["idx"], unit["data"]
        t0 = time.monotonic()
        while True:
            v = self._pio_in(dev, bp)
            if v == 0xFF:
                break
            if time.monotonic() - t0 > 0.5:
                self._pio_out(dev, bp, 0xFF)
                break
            time.sleep(0.001)
        self._pio_out(dev, bp, (addr >> 8) & 0xFF)
        try:
            self._pio_out(dev, idx, addr & 0xFF)
            return self._pio_in(dev, data)
        finally:
            self._pio_out(dev, bp, 0xFF)

    def _ite_read(self, unit, reg):
        dev, idx, data = unit["dev"], unit["idx"], unit["data"]
        self._pio_out(dev, idx, reg & 0xFF)
        return self._pio_in(dev, data)

    def _ite_bank0(self, unit):
        dev, idx, data = unit["dev"], unit["idx"], unit["data"]
        self._pio_out(dev, idx, 0x06)
        v = self._pio_in(dev, data)
        self._pio_out(dev, idx, 0x06)
        self._pio_out(dev, data, v & 0x9F)

    def _read_channel(self, unit, i):
        """Read fan channel i (0 = main fan / usually CPU_FAN); returns RPM or None."""
        prof = unit["profile"]
        if prof == "nct679x":                              # 13-bit count: 0x4B0 + 2i
            addr = (0x4B0, 0x4B2, 0x4B4)[i]
            count = (self._wf_read(unit, addr) << 5) | (self._wf_read(unit, addr + 1) & 0x1F)
            if count >= 0x1FFF:
                return 0.0
            return self.CLK_HZ / count if count >= 0x15 else None
        if prof in ("nct6771", "nct6776", "nct610"):      # 16-bit RPM register
            addr = (0x656 + 2 * i) if prof != "nct610" else (0x300 + 2 * i)
            min_rpm = int(self.CLK_HZ / (0xFFFF if prof == "nct6771" else 0x1FFF))
            v = (self._wf_read(unit, addr) << 8) | self._wf_read(unit, addr + 1)
            return float(v) if v > min_rpm else 0.0
        if prof == "nct668x":                              # 16-bit direct RPM: 0x140 + 2i (0x140 = CPU Fan)
            addr = 0x140 + 2 * i
            hi, lo = self._esio_read(unit, addr), self._esio_read(unit, addr + 1)
            if hi == 0xFF and lo == 0xF8:
                return 0.0
            return float((hi << 8) | lo)
        if prof == "ite":
            if i >= 3 and not (self._ite_read(unit, 0x0C) & (0x10 if i == 3 else 0x20)):
                return None
            lo_reg, hi_reg = self.ITE_FAN_REGS[i]
            lo = self._ite_read(unit, lo_reg)
            hi = self._ite_read(unit, hi_reg)
            v = lo | (hi << 8)
            if v <= 0x3F:
                return None
            return 0.0 if v >= 0xFFFF else self.CLK_HZ / (v * 2.0)
        return None

    def _read_unit(self, unit):
        if unit["profile"] == "ite" and unit["ite_bank"]:
            self._ite_bank0(unit)
        n = len(self.ITE_FAN_REGS) if unit["profile"] == "ite" else 3
        return [self._read_channel(unit, i) for i in range(n)]

    def _apply(self, unit):
        self.chip, self.profile, self.base, self.slot = unit["chip"], unit["profile"], unit["base"], unit["slot"]
        self.bus = unit["bus"]
        self.source = "Super I/O · " + unit["chip"]

    def sample(self):
        """One sample; returns main fan RPM (None if unreadable). Walks all detected chips and channels, taking the first non-zero reading."""
        if not self.ok or not self.units:
            return None
        readings, pick, last_err = [], None, None
        for unit in self.units:
            try:
                vals = self._read_unit(unit)
                unit["error"] = None
            except Exception as e:  # noqa: BLE001
                last_err = e
                unit["error"] = str(e)
                vals = []
            for i, v in enumerate(vals):
                readings.append({"chip": unit["chip"], "slot": unit["slot"], "channel": i, "rpm": v})
                if pick is None and v is not None and v > 0:
                    pick = (unit, i, v)
        self.channels = readings
        if last_err is not None and not readings:
            self.last_error = str(last_err)
            self.rpm = None
            self.reason = "error"
            return self.rpm
        if pick:
            unit, ch, rpm = pick
            self._apply(unit)
            self.channel, self.rpm, self._zero = ch, _round(rpm, 0), False
        else:
            self._apply(self.units[0])
            self.channel, self.rpm = 0, None
            self._zero = any(r["rpm"] == 0.0 for r in readings)
        return self.rpm

    def note(self):
        """Short fallback explanation when unreadable (used by web interface status / Hardware Inventory panel); None when readable."""
        if self.rpm is not None:
            return None
        if self.ok:
            return ("主板 Super I/O 通道读到 0 RPM（未接风扇或风扇停转）" if self._zero
                    else "主板 Super I/O 通道读数为空")
        return {"not_admin": "未以管理员身份运行（与 CPU 温度共用内核驱动）",
                "no_driver": "内核驱动未安装",
                "module": "内核驱动加载失败",
                "no_superio": "未检测到主板 Super I/O 硬件监控（笔记本 / 迷你主机走 EC）",
                "error": "主板 Super I/O 读取失败"}.get(self.reason, "CPU 风扇转速不可用")

    def info(self):
        return {"ok": self.ok, "rpm": self.rpm, "chip": self.chip, "slot": self.slot, "channel": self.channel,
                "channelLabel": ("通道 #%d" % (self.channel + 1)) if self.ok else None,
                "source": self.source, "reason": self.reason, "error": self.last_error,
                "channels": self.channels, "note": self.note()}

    def close(self):
        self._close()

    def _close(self):
        units, self.units = self.units, []
        for u in units:
            self._close_dev(u.get("dev"))
        self.ok = False


# --------------------------------------------------------------------------
# PawnIO driver install (bundled official installer vendor/pawnio/PawnIO_setup.exe, supports -install -silent)
# --------------------------------------------------------------------------
def pawnio_setup_path():
    p = os.path.join(BASE_DIR, "vendor", "pawnio", "PawnIO_setup.exe")
    return p if os.path.isfile(p) else None


def install_pawnio_driver(timeout=120):
    """Silently install the PawnIO driver (requires admin). Returns (ok, detail)."""
    setup = pawnio_setup_path()
    if not setup:
        return False, "内置驱动安装包缺失"
    if not is_admin():
        return False, "需要管理员权限才能安装驱动"
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        r = subprocess.run(
            [setup, "-install", "-silent"], capture_output=True, timeout=timeout,
            startupinfo=si, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:  # noqa: BLE001
        return False, "运行安装程序失败：%s" % e
    out = ((r.stdout or b"") + b" " + (r.stderr or b"")).decode("mbcs", "replace").strip()
    out = re.sub(r"\s+", " ", out)[:240]
    # Reinstall returns 'already installed' with a non-zero exit code while the device works; caller retries opening to confirm
    if r.returncode == 0:
        return True, "安装程序已执行"
    return False, "安装返回码 %d %s" % (r.returncode, ("：" + out) if out else "")


# --------------------------------------------------------------------------
# Collector
# --------------------------------------------------------------------------
LUID_RE = re.compile(r"luid_(0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+)")
ENG_RE = re.compile(r"^pid_\d+_luid_(0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+)_phys_\d+_eng_\d+_engtype_(.+)$")


class DirectCollector(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="direct-collector")
        self.lock = threading.Lock()
        self.snapshot = None
        self.started_at = time.time()
        self.cpu = {
            "name": cpu_name(),
            "physical": physical_cores(),
            "logical": os.cpu_count(),
            "baseMhz": None,
            "vendor": cpu_vendor(),
        }
        self.mem = read_memory()
        self.pdh = PdhGroup()
        self.gpu = GpuSensors()
        self.adl = self.gpu.adl       # Backward-compatible reference
        self.pawnio = create_cpu_sensor()
        self.fan = CpuFanSensor()      # CPU fan (motherboard Super I/O, requires admin)
        self.primary_luid = None
        self._disks = None
        self._disks_at = 0.0
        self._disk_temp = None
        self._disk_temp_at = 0.0
        self.errors = {}

    # ---- Sections ----
    def _cpu(self, vals):
        cores = []
        total = None
        for name, v in vals.get("cpu_cores", []):
            if name == "_Total":
                total = v
            else:
                try:
                    cores.append((int(name), v))
                except ValueError:
                    pass
        cores.sort()
        core_vals = [_round(_clamp(v, 0, 100), 1) for _, v in cores]
        if total is None and core_vals:
            total = sum(core_vals) / len(core_vals)
        perf = None
        for _, v in vals.get("cpu_perf", []):
            perf = v
            break
        base = None
        for _, v in vals.get("cpu_freq", []):
            base = v
            break
        if base:
            self.cpu["baseMhz"] = int(round(base))
        base_mhz = self.cpu["baseMhz"] or 0
        clock = None
        if perf is not None and base_mhz:
            clock = int(round(base_mhz * perf / 100.0))
            clock = int(_clamp(clock, 200, base_mhz * 2.0))
        elif base_mhz:
            clock = base_mhz
        return {
            "name": self.cpu["name"],
            "physical": self.cpu["physical"],
            "logical": self.cpu["logical"],
            "vendor": self.cpu["vendor"],
            "load": _round(_clamp(total, 0, 100), 1) if total is not None else None,
            "cores": core_vals,
            "clockMhz": clock,
            "baseMhz": self.cpu["baseMhz"],
            "temp": self.pawnio.temp,   # PawnIO: AMD SMN 0x59800 / Intel MSR DTS 0x1B1; None when not elevated
            "tempSource": ("Intel MSR DTS" if getattr(self.pawnio, "kind", "") == "intel" else "AMD SMN 0x59800"),
        }

    def _gpu(self, vals):
        g = self.gpu.sample()
        # PDH GPU counters (per LUID): utilization and VRAM source for AMD iGPU / non-NVML cases
        mem_items = vals.get("gpu_mem", [])
        primary = self.primary_luid
        if mem_items:
            best = max(mem_items, key=lambda it: it[1])
            m = LUID_RE.search(best[0])
            if m:
                primary = m.group(1).lower()
                self.primary_luid = primary
        pdh_mem_mb = None
        for name, v in mem_items:
            m = LUID_RE.search(name)
            if m and primary and m.group(1).lower() == primary:
                pdh_mem_mb = v / (1024.0 ** 2)
                break
        engines = {}
        for name, v in vals.get("gpu_util", []):
            m = ENG_RE.match(name)
            if not m:
                continue
            if primary and m.group(1).lower() != primary:
                continue
            eng = m.group(2).strip()
            engines[eng] = engines.get(eng, 0.0) + v
        pdh_load = None
        load3d = None
        if engines:
            pdh_load = _clamp(max(engines.values()), 0, 100)
            load3d = _clamp(engines.get("3D", 0.0), 0, 100)
        load = g["load"] if g["load"] is not None else pdh_load
        mem_used = g["memUsedMB"] if g["memUsedMB"] is not None else pdh_mem_mb
        mem_total = g["memTotalMB"]
        return {
            "name": g["name"] or "GPU",
            "temp": _round(g["temp"], 1),
            "load": _round(load, 1),
            "load3d": _round(load3d, 1),
            "memUsedMB": _round(mem_used, 0),
            "memTotalMB": _round(mem_total, 0) if mem_total is not None else None,
            # GPU power: dGPU only (NVIDIA NVML / AMD PMLog ASIC_POWER / GFX_POWER);
            # iGPU (APU) has no trustworthy independent power sensor; return None and show CPU power only.
            "power": _round(g["power"], 1),
            "powerSource": g["powerSource"],
            "provider": g["provider"],
            "integrated": g["integrated"],
            "fanRpm": _round(g["fanRpm"], 0),
            "fanPct": _round(g["fanPct"], 0),
            # Clocks (MHz): core clock for both dGPU / iGPU (NVML / ADL PMLog → OverdriveN → Overdrive5);
            # VRAM clock read on dGPU only; iGPU shares system memory (always None)
            "clockMhz": _round(g.get("clockMhz"), 0),
            "memClockMhz": _round(g.get("memClockMhz"), 0),
            "clockSource": g.get("clockSource"),
        }

    def _disk_hw_info(self):
        """Main disk (physical disk holding the system drive) model / bus / temperature; disk list refreshes every 60s, temperature every 3s."""
        now = time.monotonic()
        if self._disks is None or now - self._disks_at > 60.0:
            self._disks_at = now
            try:
                self._disks = storage_devices() or []
            except Exception:  # noqa: BLE001
                self._disks = []
        disks = self._disks
        main = next((d for d in disks if d.get("system")), disks[0] if disks else None)
        if not main:
            return None
        if now - self._disk_temp_at >= 3.0:
            self._disk_temp_at = now
            try:
                self._disk_temp = read_disk_temperature(main.get("index"), main.get("bus"))
            except Exception:  # noqa: BLE001
                self._disk_temp = None
        t = self._disk_temp or {}
        return {"model": main.get("model"), "bus": main.get("bus"),
                "temp": t.get("temp"), "tempSource": t.get("source")}

    def _disk(self, vals):
        read = write = busy = None
        for _, v in vals.get("disk_read", []):
            read = max(0.0, v)
        for _, v in vals.get("disk_write", []):
            write = max(0.0, v)
        for _, v in vals.get("disk_busy", []):
            busy = _clamp(v, 0, 100)
        hw = self._disk_hw_info() or {}
        return {
            "readMBs": _round(read / (1024.0 ** 2), 2) if read is not None else None,
            "writeMBs": _round(write / (1024.0 ** 2), 2) if write is not None else None,
            "busyPct": _round(busy, 1) if busy is not None else None,
            "model": hw.get("model"),
            "bus": hw.get("bus"),
            "temp": _round(hw.get("temp"), 1),
            "tempSource": hw.get("tempSource"),
        }

    @staticmethod
    def _network(vals):
        """Live network speed and link bandwidth: pick the busiest active NIC (highest bandwidth if all idle)."""
        rx = {n: max(0.0, v) for n, v in vals.get("net_rx", [])}
        tx = {n: max(0.0, v) for n, v in vals.get("net_tx", [])}
        bw = {n: max(0.0, v) for n, v in vals.get("net_bw", [])}
        names = [n for n in bw if bw.get(n, 0) > 0] or list(rx.keys())
        if not names:
            return None
        pick = max(names, key=lambda n: (rx.get(n, 0.0) + tx.get(n, 0.0), bw.get(n, 0.0)))
        down = rx.get(pick, 0.0)
        up = tx.get(pick, 0.0)
        link = bw.get(pick, 0.0)
        util = None
        if link > 0:
            util = _clamp((down + up) * 8.0 / link * 100.0, 0, 100)
        return {
            "name": pick,
            "downBps": _round(down, 0),
            "upBps": _round(up, 0),
            "linkBps": _round(link, 0) if link > 0 else None,
            "utilPct": _round(util, 2) if util is not None else None,
        }

    def _build(self):
        cpu_temp, cpu_power = self.pawnio.sample()
        vals = self.pdh.read_all()
        mem = read_memory() or self.mem
        if mem:
            mem = dict(mem)
            try:
                mc = None
                if getattr(self.pawnio, "kind", "") == "amd" and getattr(self.pawnio, "ok", False):
                    mc = self.pawnio.read_memory_clock(ddr5=(mem.get("type") == "DDR5"))
            except Exception:  # noqa: BLE001
                mc = None
            if mc:
                mem["clockMhz"] = mc["mclkMhz"]          # Memory controller clock UCLK/MCLK (CPU-Z basis)
                mem["dataRateMts"] = mc["dataRateMts"]   # Actual data rate (MCLK × 2, MT/s)
                mem["bclkMhz"] = mc.get("bclkMhz")
                mem["clockSource"] = "AMD SMN %s" % mc["smn"]
        cpu = self._cpu(vals)
        if getattr(self.pawnio, "kind", "") == "amd" and getattr(self.pawnio, "ok", False):
            try:
                cf = self.pawnio.read_core_freq()
            except Exception:  # noqa: BLE001
                cf = None
            bclk = getattr(self.pawnio, "bclk_mhz", None) or 100.0
            cpu["bclkMhz"] = round(bclk, 2)
            if cf:
                cpu["freqMhz"] = int(round(cf["mhz"]))
                cpu["multiplier"] = round(cf["mult"], 2)
                cpu["freqSource"] = "AMD MSR 0xC0010293"
        if cpu.get("freqMhz") is None and cpu.get("clockMhz") is not None:
            cpu["freqMhz"] = cpu["clockMhz"]
            cpu["freqSource"] = "Windows 处理器性能计数器（有效频率）"
        gpu = self._gpu(vals)
        disk = self._disk(vals)
        network = self._network(vals)
        gpu_power = gpu["power"]
        total_power = (_round(cpu_power + gpu_power, 1)
                       if (cpu_power is not None and gpu_power is not None) else None)
        fan_rpm = self.fan.sample() if self.fan is not None else None
        finfo = self.fan.info() if self.fan is not None else {}
        unavailable = []
        if cpu["temp"] is None:
            unavailable.append("cpu.temp")
        if gpu["temp"] is None:
            unavailable.append("gpu.temp")
        if gpu["load"] is None:
            unavailable.append("gpu.load")
        if cpu["load"] is None:
            unavailable.append("cpu.load")
        if network is None:
            unavailable.append("network")
        if cpu_power is None:
            unavailable.append("cpu.power")
        if gpu_power is None:
            unavailable.append("gpu.power")
        if gpu.get("clockMhz") is None:
            unavailable.append("gpu.clock")
        if gpu.get("memClockMhz") is None and gpu.get("integrated") is not True:
            unavailable.append("gpu.memClock")
        if total_power is None:
            unavailable.append("totalPower")
        if disk.get("temp") is None:
            unavailable.append("ssd.temp")
        if fan_rpm is None:
            unavailable.append("fans.cpu")
        for k in ("noise", "ram.temp", "psu.temp"):
            unavailable.append(k)
        return {
            "ok": True,
            "source": "direct",
            "ts": int(time.time() * 1000),
            "host": host_name(),
            "intervalMs": int(SAMPLE_INTERVAL * 1000),
            "cpu": cpu,
            "gpu": gpu,
            "memory": mem,
            "disk": disk,
            "network": network,
            "power": {"cpu": cpu_power, "gpu": gpu_power, "total": total_power},
            "fans": {
                "cpu": _round(fan_rpm, 0) if fan_rpm is not None else None,
                "cpuSource": finfo.get("source") if fan_rpm is not None else None,
                "cpuChannel": finfo.get("channel") if fan_rpm is not None else None,
                "cpuNote": finfo.get("note") if fan_rpm is None else None,
                # Raw readings of every detected Super I/O fan channel, for cross-checking AIDA64 'Cooling Fans'
                "cpuChannels": [
                    {"chip": c.get("chip"), "slot": c.get("slot"), "channel": c.get("channel"), "rpm": _round(c.get("rpm"), 0)}
                    for c in (finfo.get("channels") or [])
                ] or None,
                "gpu": gpu.get("fanRpm"), "case": None, "exhaust": None, "pump": None, "psu": None,
            },
            "noise": None,
            "unavailable": unavailable,
        }

    def run(self):
        self.pdh.prime()
        while True:
            t0 = time.monotonic()
            try:
                self.pdh.collect()
                snap = self._build()
                snap["_mono"] = time.monotonic()
                with self.lock:
                    self.snapshot = snap
            except Exception as e:  # noqa: BLE001
                self.errors["loop"] = repr(e)
            delay = max(0.05, SAMPLE_INTERVAL - (time.monotonic() - t0))
            time.sleep(delay)

    def get(self):
        with self.lock:
            snap = self.snapshot
        if not snap:
            return None
        age_ms = int((time.monotonic() - snap["_mono"]) * 1000)
        out = {k: v for k, v in snap.items() if not k.startswith("_")}
        out["ageMs"] = age_ms
        out["stale"] = age_ms > 3000
        return out

    def info(self):
        gi = self.gpu.info()
        p = self.pawnio
        return {
            "pdh": {"ok": self.pdh.ok, "failed": dict(self.pdh.failed)},
            "gpu": gi,
            "adl": gi["adl"],          # Backward-compatible field
            "nvml": gi["nvml"],
            "pawnio": {"ok": p.ok, "error": p.last_error,
                       "code": getattr(p, "error_code", None),
                       "reason": getattr(p, "reason", None),
                       "kind": getattr(p, "kind", None),
                       "admin": is_admin()},
            "fan": self.fan.info() if self.fan is not None else {},
            "cpu": self.cpu,
            "errors": dict(self.errors),
        }

    def retry_sensors(self, install_driver=False):
        """Re-probe CPU / GPU sensors (safe to call repeatedly at runtime without restarting the service).

        With install_driver=True, first try a silent PawnIO driver install (for "driver not installed" cases).
        Returns {"installed": bool|None, "installDetail": str|None, "pawnio": {...}, "gpu": {...}}.
        """
        res = {"installed": None, "installDetail": None}
        if install_driver:
            ok, detail = install_pawnio_driver()
            res["installed"] = ok
            res["installDetail"] = detail
        # ---- CPU sensor (PawnIO)
        old = self.pawnio
        try:
            new = create_cpu_sensor()
        except Exception as e:  # noqa: BLE001
            new = old
            self.errors["retry.cpu"] = repr(e)
        try:
            if getattr(new, "ok", False) or not getattr(old, "ok", False):
                self.pawnio = new
        except Exception:  # noqa: BLE001
            pass
        # ---- CPU fan (motherboard Super I/O, shares kernel driver with CPU temperature)
        try:
            newf = CpuFanSensor()
            if newf.ok or not getattr(self.fan, "ok", False):
                oldf, self.fan = self.fan, newf
                if oldf is not None:
                    try:
                        oldf.close()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as e:  # noqa: BLE001
            self.errors["retry.fan"] = repr(e)
        # ---- GPU sensor: rebuild when unavailable or temperature is empty
        gi = self.gpu.info()
        need_gpu = (not gi.get("ok")) or self.gpu.sample().get("temp") is None
        if need_gpu:
            try:
                newg = GpuSensors()
                ngi = newg.info()
                if ngi.get("ok") or not gi.get("ok"):
                    self.gpu = newg
                    self.adl = newg.adl
                    self.primary_luid = None
            except Exception as e:  # noqa: BLE001
                self.errors["retry.gpu"] = repr(e)
        info = self.info()
        res["pawnio"] = info["pawnio"]
        res["fan"] = info.get("fan")
        res["gpu"] = info["gpu"]
        res["pdh"] = info["pdh"]
        res["admin"] = info["pawnio"]["admin"]
        return res


COLLECTOR = DirectCollector()
STARTED = time.time()


# --------------------------------------------------------------------------
# Hardware inventory (/api/inventory): shared by the Hardware Inventory panel, web API and diagnostic report
# Lists only hardware and channels affecting data reads; status per row: ok / warn / bad / na (not applicable) / plain (info)
# --------------------------------------------------------------------------
_DMI_CACHE = {}
_DMI_DONE = False


def _row(k, v, s="plain"):
    return {"k": k, "v": v, "s": s}


def os_caption():
    try:
        wv = sys.getwindowsversion()
        return "%s · 内部版本 %d" % ("Windows 11" if wv.build >= 22000 else "Windows 10", wv.build)
    except Exception:  # noqa: BLE001
        return "Windows"


def file_version(path):
    """Read PE file version (e.g. 30.0.13023.4001); returns None if unreadable."""
    try:
        ver = ctypes.WinDLL("version")
        ver.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wt.DWORD
        ver.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p]
        ver.GetFileVersionInfoW.restype = wt.BOOL
        ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                       ctypes.POINTER(wt.UINT)]
        ver.VerQueryValueW.restype = wt.BOOL
        dummy = wt.DWORD(0)
        size = ver.GetFileVersionInfoSizeW(path, ctypes.byref(dummy))
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return None
        ptr = ctypes.c_void_p()
        n = wt.UINT(0)
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(n)) or not ptr.value:
            return None
        ms, ls = struct.unpack_from("<II", ctypes.string_at(ptr, 16), 8)
        return "%d.%d.%d.%d" % ((ms >> 16) & 0xFFFF, ms & 0xFFFF, (ls >> 16) & 0xFFFF, ls & 0xFFFF)
    except Exception:  # noqa: BLE001
        return None


def _system_dll_version(name):
    """Find a DLL in the system search path and read its version (atiadlxx.dll / nvml.dll)."""
    try:
        k = ctypes.WinDLL("kernel32")
        k.SearchPathW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, wt.LPWSTR,
                                  ctypes.POINTER(wt.LPWSTR)]
        k.SearchPathW.restype = wt.DWORD
        buf = ctypes.create_unicode_buffer(520)
        part = wt.LPWSTR()
        if k.SearchPathW(None, name, None, 520, buf, ctypes.byref(part)):
            return file_version(buf.value)
    except Exception:  # noqa: BLE001
        pass
    return None


def _smbios_strings(tbl, start):
    out, cur = [], bytearray()
    i = start
    while i < len(tbl):
        c = tbl[i]
        i += 1
        if c == 0:
            if not cur:
                # An empty string set is also two consecutive zeros; one was consumed, eat the remaining one
                return out, (i + 1 if i < len(tbl) and tbl[i] == 0 else i)
            out.append(cur.decode("utf-8", "replace").strip())
            cur = bytearray()
        else:
            cur.append(c)
    return out, i


_SMBIOS_MEM_TYPES = {0x02: "DRAM", 0x18: "DDR3", 0x1A: "DDR4", 0x1B: "LPDDR", 0x1C: "LPDDR2",
                     0x1D: "LPDDR3", 0x1E: "LPDDR4", 0x1F: "非易失内存", 0x20: "HBM", 0x21: "HBM2",
                     0x22: "DDR5", 0x23: "LPDDR5", 0x24: "HBM3"}


def _parse_smbios(raw):
    """Read BIOS / motherboard model (types 0/1/2) and memory module info (type 17) from the raw GetSystemFirmwareTable('RSMB') table."""
    res = {}
    if len(raw) < 8:
        return res
    tbl = raw[8:]
    off = 0
    mods = []
    while off + 4 <= len(tbl):
        stype, slen = tbl[off], tbl[off + 1]
        if slen < 4 or off + slen > len(tbl):
            break
        strs, nxt = _smbios_strings(tbl, off + slen)

        def s(i, _strs=strs):
            return _strs[i - 1] if 0 < i <= len(_strs) else ""

        if stype == 0 and "biosVersion" not in res:
            res["biosVendor"] = s(tbl[off + 4])
            res["biosVersion"] = s(tbl[off + 5])
            res["biosDate"] = s(tbl[off + 8])
        elif stype == 1 and "systemProduct" not in res:
            res["systemVendor"] = s(tbl[off + 4])
            res["systemProduct"] = s(tbl[off + 5])
        elif stype == 2 and "boardProduct" not in res:
            res["boardVendor"] = s(tbl[off + 4])
            res["boardProduct"] = s(tbl[off + 5])
        elif stype == 17 and slen >= 0x15:
            size_mb = struct.unpack_from("<H", tbl, off + 0x0C)[0]
            if size_mb == 0x7FFF and slen >= 0x20:          # Extended size (MB, low 31 bits)
                size_mb = struct.unpack_from("<I", tbl, off + 0x1C)[0] & 0x7FFFFFFF
            elif size_mb & 0x8000:                           # Size is in KB
                size_mb = (size_mb & 0x7FFF) / 1024.0
            if size_mb > 0:                                  # 0 / 0xFFFF means not installed or unknown
                speed = struct.unpack_from("<H", tbl, off + 0x15)[0] if slen >= 0x17 else 0
                cfg = struct.unpack_from("<H", tbl, off + 0x20)[0] if slen >= 0x22 else 0
                if not cfg:
                    cfg = speed
                mtype = _SMBIOS_MEM_TYPES.get(tbl[off + 0x12], "")
                loc = s(tbl[off + 0x10])
                mfg = s(tbl[off + 0x17]) if slen >= 0x18 else ""
                part = s(tbl[off + 0x1A]) if slen >= 0x1B else ""
                mods.append({
                    "locator": loc, "bank": s(tbl[off + 0x11]), "sizeMB": size_mb,
                    "type": mtype, "speed": speed or None, "configured": cfg or None,
                    "manufacturer": "" if mfg.lower() in ("unknown", "no dimm", "not specified") else mfg,
                    "part": "" if part.lower() in ("unknown", "no dimm", "not specified") else part,
                })
        off = nxt
        if stype == 127:
            break
    if mods:
        res["memModules"] = mods
        types = [m["type"] for m in mods if m.get("type")]
        if types:
            res["memType"] = max(set(types), key=types.count)
        speeds = [m["configured"] or m["speed"] for m in mods if (m.get("configured") or m.get("speed"))]
        rated = [m["speed"] for m in mods if m.get("speed")]
        if speeds:
            res["memFreqMhz"] = max(set(speeds), key=speeds.count)
        if rated:
            res["memRatedMhz"] = max(rated)
        res["memTotalGB"] = round(sum(m["sizeMB"] for m in mods) / 1024.0, 1)
    return res


_MEM_HW_CACHE = {}


def memory_hardware():
    """Memory module specs (SMBIOS type 17): type / configured frequency / module count / module size. Returns {} if unreadable."""
    if _MEM_HW_CACHE:
        return _MEM_HW_CACHE
    d = dmi_info()
    mods = d.get("memModules") or []
    if not mods:
        return {}
    cnt = len(mods)
    total = d.get("memTotalGB")
    mtype = d.get("memType") or ""
    freq = d.get("memFreqMhz") or 0
    sizes = [m.get("sizeMB", 0) for m in mods]
    if cnt > 1 and len(set(sizes)) == 1 and sizes[0]:
        size_txt = "%d×%g GB" % (cnt, round(sizes[0] / 1024.0, 1))
    elif total:
        size_txt = "%d 条 · 共 %g GB" % (cnt, total)
    else:
        size_txt = "%d 条" % cnt
    bits = []
    if mtype and freq:
        bits.append("%s-%d" % (mtype, freq))
    elif freq:
        bits.append("%d MT/s" % freq)
    elif mtype:
        bits.append(mtype)
    bits.append(size_txt)
    _MEM_HW_CACHE.update({
        "type": mtype or None, "freqMhz": freq or None, "ratedMhz": d.get("memRatedMhz"),
        "count": cnt, "totalGB": total, "modules": mods, "label": " · ".join(bits),
    })
    return _MEM_HW_CACHE


def dmi_info():
    """Motherboard / BIOS info from the SMBIOS firmware table (not WMI, which is slow and can be disabled). Returns {} on failure."""
    global _DMI_DONE
    if _DMI_DONE:
        return _DMI_CACHE
    _DMI_DONE = True
    try:
        k = ctypes.WinDLL("kernel32")
        k.GetSystemFirmwareTable.argtypes = [wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        k.GetSystemFirmwareTable.restype = wt.DWORD
        size = k.GetSystemFirmwareTable(0x52534D42, 0, None, 0)     # 'RSMB'
        if size:
            buf = ctypes.create_string_buffer(size)
            if k.GetSystemFirmwareTable(0x52534D42, 0, buf, size) == size:
                _DMI_CACHE.update(_parse_smbios(buf.raw[:size]))
    except Exception:  # noqa: BLE001
        pass
    return _DMI_CACHE


def storage_devices():
    """Physical disks (model + bus) via IOCTL_STORAGE_QUERY_PROPERTY (no admin needed); returns [] on failure."""
    bus_names = {1: "SCSI", 3: "ATA", 7: "USB", 8: "RAID", 10: "SAS", 11: "SATA",
                 14: "虚拟磁盘", 16: "存储池", 17: "NVMe", 19: "UFS"}
    out = []
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD,
                                  wt.HANDLE]
        k.CreateFileW.restype = wt.HANDLE
        k.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                      wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.DeviceIoControl.restype = wt.BOOL
        k.CloseHandle.argtypes = [wt.HANDLE]
        invalid = ctypes.c_void_p(-1).value
        for i in range(8):
            h = k.CreateFileW(r"\\.\PhysicalDrive%d" % i, 0, 3, None, 3, 0, None)  # Open with shared read/write access
            if not h or h == invalid:
                continue
            try:
                q = ctypes.create_string_buffer(struct.pack("<III", 0, 0, 0), 12)
                buf = ctypes.create_string_buffer(1024)
                got = wt.DWORD(0)
                if not k.DeviceIoControl(h, 0x002D1400, q, 12, buf, 1024, ctypes.byref(got), None):
                    continue
                if got.value < 36:
                    continue
                b = buf.raw[:got.value]
                vo, po, _ro, _so, bus = struct.unpack_from("<IIIII", b, 12)

                def s_at(off, _b=b):
                    if not off or off >= len(_b):
                        return ""
                    end = _b.find(b"\0", off)
                    return _b[off:(end if end >= 0 else len(_b))].decode("latin-1", "replace").strip()

                model = " ".join(x for x in (s_at(vo), s_at(po)) if x) or "磁盘 #%d" % i
                out.append({"index": i, "model": model, "bus": bus_names.get(bus, "总线 %d" % bus)})
            finally:
                k.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass
    sys_idx = system_disk_index()
    for d in out:
        d["system"] = (d["index"] == sys_idx) if sys_idx is not None else (d["index"] == out[0]["index"])
    return out


_SYS_DISK = {"done": False, "index": None}


def _storage_handle(path, access=0, share=3):
    """Open a storage device handle; returns (kernel32, handle), or (None, None) on failure."""
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD,
                                  wt.HANDLE]
        k.CreateFileW.restype = wt.HANDLE
        k.CloseHandle.argtypes = [wt.HANDLE]
        k.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                      wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.DeviceIoControl.restype = wt.BOOL
        h = k.CreateFileW(path, access, share, None, 3, 0, None)
        if not h or h == ctypes.c_void_p(-1).value:
            return None, None
        return k, h
    except Exception:  # noqa: BLE001
        return None, None


def system_disk_index():
    """Physical disk index containing the system drive (C:) via IOCTL_STORAGE_GET_DEVICE_NUMBER. Returns None on failure."""
    if _SYS_DISK["done"]:
        return _SYS_DISK["index"]
    _SYS_DISK["done"] = True
    idx = None
    try:
        k, h = _storage_handle("\\\\.\\C:", 0, 3)
        if k:
            try:
                out = ctypes.create_string_buffer(16)
                got = wt.DWORD(0)
                if k.DeviceIoControl(h, 0x002D1080, None, 0, out, 16, ctypes.byref(got), None) and got.value >= 12:
                    idx = struct.unpack_from("<III", out.raw, 0)[1]
            finally:
                k.CloseHandle(h)
    except Exception:  # noqa: BLE001
        idx = None
    _SYS_DISK["index"] = idx
    return idx


def _parse_temp_descriptor(raw):
    """Parse STORAGE_TEMPERATURE_DATA_DESCRIPTOR (entries start at offset 24, 16 bytes each); returns degrees Celsius or None."""
    try:
        if len(raw) < 28:
            return None
        cnt = struct.unpack_from("<H", raw, 12)[0]
        if cnt <= 0 or cnt > 32:
            return None
        first = None
        for j in range(cnt):
            off = 24 + j * 16
            if off + 4 > len(raw):
                break
            idx, temp = struct.unpack_from("<Hh", raw, off)
            if temp <= 0 or temp > 120:
                continue
            if idx == 0:            # Index 0 = composite temperature
                return float(temp)
            if first is None:
                first = temp
        return float(first) if first is not None else None
    except Exception:  # noqa: BLE001
        return None


class _AtaPassThroughEx(ctypes.Structure):
    _fields_ = [("Length", wt.USHORT), ("AtaFlags", wt.USHORT),
                ("PathId", ctypes.c_ubyte), ("TargetId", ctypes.c_ubyte),
                ("Lun", ctypes.c_ubyte), ("ReservedAsUchar", ctypes.c_ubyte),
                ("DataTransferLength", wt.ULONG), ("TimeoutValue", wt.ULONG),
                ("ReservedAsUlong", wt.ULONG), ("DataBufferOffset", ctypes.c_void_p),
                ("PreviousTaskFile", ctypes.c_ubyte * 8), ("CurrentTaskFile", ctypes.c_ubyte * 8)]


def _ata_smart_temp(path):
    """SATA disk fallback: read SMART attribute 194 (temperature) via ATA PASS-THROUGH. Requires admin. Returns None on failure."""
    k, h = _storage_handle(path, 0xC0000000, 3)      # GENERIC_READ | GENERIC_WRITE
    if not k:
        return None
    try:
        n = ctypes.sizeof(_AtaPassThroughEx)
        buf = ctypes.create_string_buffer(n + 512)
        ata = _AtaPassThroughEx()
        ata.Length = n
        ata.AtaFlags = 0x02 | 0x04                    # DATA_IN | DRDY_REQUIRED
        ata.DataTransferLength = 512
        ata.TimeoutValue = 10
        ata.DataBufferOffset = n
        tf = ata.CurrentTaskFile
        tf[0], tf[1], tf[2], tf[3], tf[4], tf[5], tf[6], tf[7] = 0xD0, 0x01, 0x01, 0x00, 0x4F, 0xC2, 0xA0, 0xB0
        ctypes.memmove(buf, ctypes.byref(ata), n)
        got = wt.DWORD(0)
        if not k.DeviceIoControl(h, 0x0004D014, buf, n, buf, n + 512, ctypes.byref(got), None):
            return None
        data = buf.raw[n:n + 512]
        for off in range(2, 512 - 11, 12):            # SMART attribute table starts at offset 2, 12 bytes per entry
            aid = data[off]
            if aid == 0:
                break
            if aid == 194:
                t = data[off + 6]                     # First byte of raw value is temperature (°C)
                if 0 < t <= 120:
                    return {"temp": float(t), "source": "ATA SMART"}
                break
    except Exception:  # noqa: BLE001
        pass
    finally:
        k.CloseHandle(h)
    return None


def read_disk_temperature(index, bus=None):
    """Read physical disk temperature. Returns {"temp": float, "source": str} or None.
    Primary path StorageDeviceTemperatureProperty (NVMe and some SATA, no admin needed);
    on failure for non-NVMe devices fall back to ATA SMART READ DATA (SATA, requires admin)."""
    if index is None:
        return None
    try:
        index = int(index)
    except (TypeError, ValueError):
        return None
    if index < 0:
        return None
    path = "\\\\.\\PhysicalDrive%d" % index
    try:
        k, h = _storage_handle(path, 0, 3)
        if k:
            try:
                q = struct.pack("<III", 52, 0, 0)     # StorageDeviceTemperatureProperty
                out = ctypes.create_string_buffer(1024)
                got = wt.DWORD(0)
                if k.DeviceIoControl(h, 0x002D1400, q, len(q), out, 1024, ctypes.byref(got), None) and got.value >= 24:
                    t = _parse_temp_descriptor(out.raw[:got.value])
                    if t is not None:
                        return {"temp": t, "source": "系统存储接口（温度属性）"}
            finally:
                k.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass
    if bus and str(bus).upper() == "NVME":
        return None
    return _ata_smart_temp(path)


def pawnio_driver_state():
    """Whether the PawnIO driver is installed and its version (driver file version from the service ImagePath). Returns (installed, version)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\PawnIO") as k:
            img = str(winreg.QueryValueEx(k, "ImagePath")[0])
    except Exception:  # noqa: BLE001
        return False, None
    ver = None
    try:
        path = img.replace("\\??\\", "")
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        if path.lower().startswith("\\systemroot\\"):
            path = os.path.join(root, path[len("\\systemroot\\"):])
        if os.path.isfile(path):
            ver = file_version(path)
    except Exception:  # noqa: BLE001
        ver = None
    return True, ver


def _pawnio_fix(reason):
    if reason == "no_driver":
        return "点「重新检测」会先自动安装程序内置的内核驱动，再重试"
    if reason == "not_admin":
        return "程序未以管理员身份运行；请从托盘退出后重新双击程序（会请求管理员权限）"
    if reason == "module":
        return "内核驱动加载失败；点「重新检测」重试，仍失败请导出诊断报告"
    return "点「重新检测」重试；仍失败请导出诊断报告"


def collect_inventory():
    """Local hardware inventory + data-channel status (shared by the Hardware Inventory panel and the diagnostic report)."""
    adm = is_admin()
    try:
        info = COLLECTOR.info()
    except Exception:  # noqa: BLE001
        info = {}
    pinfo = info.get("pawnio") or {}
    gi = info.get("gpu") or {}
    cpu = getattr(COLLECTOR, "cpu", {}) or {}
    try:
        snap = COLLECTOR.get() or {}
    except Exception:  # noqa: BLE001
        snap = {}
    intel = (pinfo.get("kind") or ("intel" if cpu.get("vendor") == "intel" else "amd")) == "intel"
    cpu_src = "Intel MSR 0x1B1 DTS" if intel else "AMD SMN 0x59800"
    pwr_src = "MSR 0x606/0x611 RAPL 能量计数器" if intel else "MSR 0xC0010299/0xC001029B 能量计数器"

    # ---------------- Hardware
    hw = []
    ident = ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            ident = str(winreg.QueryValueEx(k, "Identifier")[0]).strip()
    except Exception:  # noqa: BLE001
        ident = ""
    v = "%s · %s 核 %s 线程" % (cpu.get("name") or "—", cpu.get("physical") or "?", cpu.get("logical") or "?")
    _cs = snap.get("cpu") or {}
    if _cs.get("freqMhz") is not None:
        v += " · 当前 %d MHz" % _cs["freqMhz"]
    if ident:
        v += " · " + ident
    hw.append(_row("处理器", v, "ok"))

    dmi = dmi_info()
    board = " ".join(x for x in (dmi.get("boardVendor"), dmi.get("boardProduct")) if x)
    hw.append(_row("主板", board or "SMBIOS 未提供主板型号", "ok" if board else "na"))
    bios = " ".join(x for x in (dmi.get("biosVendor"), dmi.get("biosVersion")) if x)
    if bios:
        hw.append(_row("BIOS", bios + (" · " + dmi["biosDate"] if dmi.get("biosDate") else ""), "ok"))
    try:
        mem = read_memory()
    except Exception:  # noqa: BLE001
        mem = None
    mem_txt = "%.1f GB · 已用 %.1f GB（%d%%）" % (mem["totalGB"], mem["usedGB"], mem["load"]) if mem else "读取失败"
    try:
        mh = memory_hardware()
    except Exception:  # noqa: BLE001
        mh = {}
    if mh.get("label"):
        mem_txt += " · " + mh["label"]
    ms = snap.get("memory") or {}
    if ms.get("clockMhz") is not None:
        mem_txt += " · 当前 %.1f MHz（等效 %d MT/s）" % (ms["clockMhz"], ms.get("dataRateMts") or round(ms["clockMhz"] * 2))
    hw.append(_row("内存", mem_txt, "ok" if mem else "bad"))
    try:
        ads = dxgi_adapters()
    except Exception:  # noqa: BLE001
        ads = []
    if ads:
        for a in ads:
            nm = (a.get("name") or "GPU").strip()
            if APU_NAME_RE.search(nm):
                kind = "核显"
            elif DGPU_NAME_RE.search(nm):
                kind = "独显"
            else:
                kind = "独显" if a.get("dedicatedMB", 0) >= 512 else "核显"
            hw.append(_row("显卡", "%s · %s · %.1f GB 显存 · PCI %04X:%04X" % (
                nm, kind, a.get("dedicatedMB", 0) / 1024.0, a.get("vendor", 0), a.get("deviceId", 0)), "ok"))
    else:
        hw.append(_row("显卡", "未枚举到硬件显卡", "warn"))
    disks = storage_devices()
    main_disk = next((d for d in disks if d.get("system")), None)
    for d in disks[:4]:
        txt = "%s · %s" % (d.get("model"), d.get("bus"))
        if d.get("system"):
            txt += " · 主硬盘"
        dt = read_disk_temperature(d.get("index"), d.get("bus")) if d.get("index") is not None else None
        if dt:
            txt += " · 当前 %.1f °C" % dt["temp"]
        hw.append(_row("磁盘", txt, "ok"))
    if len(disks) > 4:
        hw.append(_row("", "… 另有 %d 块磁盘" % (len(disks) - 4), "na"))
    if not disks:
        hw.append(_row("磁盘", "未识别到物理磁盘", "na"))

    # ---------------- Data channels
    ch = []
    if pinfo.get("ok"):
        t = (snap.get("cpu") or {}).get("temp")
        if t is not None:
            ch.append(_row("CPU 温度", "%s · 当前 %.1f °C" % (cpu_src, t), "ok"))
        else:
            ch.append(_row("CPU 温度", "%s · 模块已加载但读数为空；点「重新检测」重试" % cpu_src, "warn"))
        p = (snap.get("power") or {}).get("cpu")
        if p is not None:
            ch.append(_row("CPU 功耗", "%s · 当前 %.1f W（封装）" % (pwr_src, p), "ok"))
        else:
            ch.append(_row("CPU 功耗", "%s · 尚无有效差值，等待下一次采样；持续为空请重新检测" % pwr_src, "warn"))
    else:
        why = describe_pawnio_reason(pinfo.get("reason"))
        if pinfo.get("code") is not None:
            why += "（err=%s）" % pinfo.get("code")
        ch.append(_row("CPU 温度", "%s · 未就绪：%s。%s" % (cpu_src, why, _pawnio_fix(pinfo.get("reason"))), "bad"))
        ch.append(_row("CPU 功耗", "%s · 未就绪（与 CPU 温度同一内核驱动，就绪后自动恢复）" % pwr_src, "bad"))

    # CPU current frequency (falls back to Windows effective frequency without PawnIO)
    if _cs.get("freqMhz") is not None:
        ftxt = "%s · 当前 %d MHz" % (_cs.get("freqSource") or "动态读取", _cs["freqMhz"])
        ch.append(_row("CPU 当前频率", ftxt, "ok"))
    else:
        ch.append(_row("CPU 当前频率", "— · 未读取到 CPU 频率", "na"))

    provider = gi.get("provider")
    if gi.get("ok"):
        gname = gi.get("name") or "GPU"
        if provider == "nvidia":
            src, gver = "NVIDIA NVML", _system_dll_version("nvml.dll")
            tag = gname
        else:
            src, gver = "AMD ADL", _system_dll_version("atiadlxx.dll")
            tag = gname + (" · 核显" if gi.get("integrated") else " · 独显")
        gsrc = src + (" · 驱动 " + gver if gver else "")
        gt = (snap.get("gpu") or {}).get("temp")
        ch.append(_row("GPU 温度", "%s · %s%s" % (gsrc, tag, " · 当前 %.1f °C" % gt if gt is not None else " · 读数暂为空"),
                       "ok" if gt is not None else "warn"))
        if provider == "nvidia":
            ch.append(_row("GPU 功耗", "NVIDIA NVML · 独显功耗直读", "ok"))
        elif gi.get("integrated"):
            ch.append(_row("GPU 功耗", "— · 核显（APU）没有独立功耗传感器，页面只显示 CPU 功耗", "na"))
        elif gi.get("powerSupported"):
            psrc = (snap.get("gpu") or {}).get("powerSource")
            ch.append(_row("GPU 功耗", str(psrc) if psrc else "AMD ADL PMLog", "ok"))
        else:
            ch.append(_row("GPU 功耗", "— · 该显卡驱动未提供 PMLog 功耗接口，保持「—」不伪造", "na"))
        gsnap = snap.get("gpu") or {}
        gclk, gmclk = gsnap.get("clockMhz"), gsnap.get("memClockMhz")
        csrc = gsnap.get("clockSource") or src
        if gclk is not None:
            ch.append(_row("GPU 频率", "%s · 当前 %d MHz" % (csrc, gclk), "ok"))
        elif gi.get("integrated"):
            ch.append(_row("GPU 频率", "— · 核显驱动未返回核心频率，保持「—」不伪造", "na"))
        else:
            ch.append(_row("GPU 频率", "— · %s 未返回核心频率（驱动版本过旧或接口不支持）" % src, "warn"))
        if gi.get("integrated"):
            note = ("（内存 %s）" % mh["label"]) if mh.get("label") else ""
            ch.append(_row("显存频率", "— · 核显共享系统内存%s，无独立显存频率" % note, "na"))
        elif gmclk is not None:
            ch.append(_row("显存频率", "%s · 当前 %d MHz" % (csrc, gmclk), "ok"))
        else:
            ch.append(_row("显存频率", "— · %s 未返回显存频率（驱动版本过旧或接口不支持）" % src, "warn"))
    else:
        vendor_ids = {int(a.get("vendor", 0)) for a in ads} if ads else set()
        if vendor_ids and vendor_ids == {0x8086}:
            note = "Intel 显卡暂未接入温度 / 功耗 / 频率接口（未接 IGCL），页面只显示利用率与显存"
            ch.append(_row("GPU 温度", "— · " + note, "na"))
            ch.append(_row("GPU 功耗", "— · " + note, "na"))
            ch.append(_row("GPU 频率", "— · " + note, "na"))
            ch.append(_row("显存频率", "— · " + note, "na"))
        else:
            adl = gi.get("adl") or {}
            err = (adl.get("error") or (gi.get("nvml") or {}).get("error") or "").strip()
            extra = []
            if adl.get("adapterCount") is not None:
                extra.append("ADL 适配器 %s 个" % adl.get("adapterCount"))
            if adl.get("tempMethod"):
                extra.append("温度接口 %s" % adl.get("tempMethod"))
            why = err or "ADL 与 NVML 均未返回可用显卡"
            ch.append(_row("GPU 温度", "未识别：%s%s。点「重新检测」重试；仍失败请导出诊断报告" % (
                why, ("（" + "，".join(extra) + "）") if extra else ""), "bad"))
            ch.append(_row("GPU 功耗", "— · 随 GPU 识别一同恢复", "na"))
            ch.append(_row("GPU 频率", "— · 随 GPU 识别一同恢复", "na"))
            ch.append(_row("显存频率", "— · 随 GPU 识别一同恢复", "na"))

    if main_disk:
        if main_disk.get("index") is None:
            ch.append(_row("磁盘温度", "%s · 未取到磁盘编号，跳过温度读取" % (main_disk.get("model") or "主硬盘"), "na"))
        else:
            dt = read_disk_temperature(main_disk.get("index"), main_disk.get("bus"))
            if dt and dt.get("temp") is not None:
                ch.append(_row("磁盘温度", "%s · %s · 当前 %.1f °C" % (
                    dt.get("source") or "系统存储接口", main_disk.get("model") or "主硬盘", dt["temp"]), "ok"))
            else:
                ch.append(_row("磁盘温度", "%s · 未返回温度（部分 SATA 硬盘需管理员权限，或驱动未提供温度属性）" % (
                    main_disk.get("model") or "主硬盘"), "na"))

    if ms.get("clockMhz") is not None:
        ch.append(_row("内存频率", "%s · 当前 %.1f MHz（等效 %d MT/s）" % (
            ms.get("clockSource") or "动态读取", ms["clockMhz"],
            ms.get("dataRateMts") or round(ms["clockMhz"] * 2)), "ok"))
    elif ms.get("freqMhz"):
        ch.append(_row("内存频率", "SMBIOS 类型 17 · %d MHz（配置值，动态频率不可用）" % ms["freqMhz"], "warn"))
    else:
        ch.append(_row("内存频率", "— · 未读取到动态内存频率", "na"))

    fan = info.get("fan") or {}
    fan_rpm = (snap.get("fans") or {}).get("cpu")
    if fan_rpm is not None:
        ch.append(_row("CPU 风扇转速", "%s · %s · 当前 %d RPM" % (
            fan.get("source") or "主板 Super I/O", fan.get("channelLabel") or "通道 #1", fan_rpm), "ok"))
    elif fan.get("ok"):
        ch.append(_row("CPU 风扇转速", "%s · %s · 读到 0 RPM（未接风扇或风扇停转）" % (
            fan.get("source") or "主板 Super I/O", fan.get("channelLabel") or "通道 #1"), "warn"))
    else:
        ch.append(_row("CPU 风扇转速", "— · " + (fan.get("note") or "未检测到主板 Super I/O 硬件监控"), "na"))

    pdh = info.get("pdh") or {}
    failed = pdh.get("failed") or {}
    if pdh.get("ok"):
        if failed:
            ch.append(_row("系统计数器", "Windows PDH · 部分计数器不可用：%s" % "、".join(list(failed)[:4]), "warn"))
        else:
            ch.append(_row("系统计数器", "Windows PDH · CPU 负载 / 磁盘 / 网速 / GPU 占用", "ok"))
    else:
        ch.append(_row("系统计数器", "Windows PDH 不可用 · CPU 负载 / 磁盘 / 网速无法读取，点「重新检测」重试", "bad"))

    # ---------------- Runtime environment
    env = []
    if adm:
        env.append(_row("权限", "管理员（可读取 CPU 温度与封装功耗）", "ok"))
    else:
        env.append(_row("权限", "标准用户（未提权）· CPU 温度 / 封装功耗不可读；请以管理员身份运行", "bad"))
    inst, drv = pawnio_driver_state()
    if pinfo.get("ok"):
        env.append(_row("内核驱动", "已就绪" + (" · v" + drv if drv else ""), "ok"))
    else:
        why = {"no_driver": "未安装，点「重新检测」会自动安装",
               "not_admin": "已安装，但未以管理员身份运行",
               "module": "加载失败，点「重新检测」重试"}.get(
                   pinfo.get("reason"), describe_pawnio_reason(pinfo.get("reason")))
        env.append(_row("内核驱动", why, "bad"))

    groups = [{"title": "硬件", "rows": hw},
              {"title": "数据通道", "rows": ch},
              {"title": "运行环境", "rows": env}]
    issues = sum(1 for g in groups for r in g["rows"] if r["s"] in ("bad", "warn"))
    return {
        "ts": int(time.time() * 1000),
        "host": host_name(),
        "os": os_caption(),
        "admin": adm,
        "issues": issues,
        "summary": "全部就绪" if issues == 0 else ("%d 项需处理" % issues),
        "groups": groups,
    }


def inventory_text(inv):
    mark = {"ok": "✓", "warn": "!", "bad": "×", "na": "-", "plain": " "}
    lines = ["硬件识别：%s · %s · %s  （%s）" % (
        inv.get("host"), inv.get("os"), "管理员" if inv.get("admin") else "标准用户", inv.get("summary"))]
    for g in inv.get("groups", []):
        lines.append("[%s]" % g.get("title"))
        for r in g.get("rows", []):
            lines.append("  %s %-10s %s" % (mark.get(r.get("s"), " "), r.get("k") or "", r.get("v") or ""))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Diagnostic report: records raw interface return codes for CPU temperature / GPU detection for remote troubleshooting
# --------------------------------------------------------------------------
def build_diagnostics():
    import platform
    lines = []

    def add(k, v=""):
        lines.append(("%-16s %s" % ("[" + k + "]", v)).rstrip())

    add("时间", time.strftime("%Y-%m-%d %H:%M:%S"))
    try:
        wv = sys.getwindowsversion()
        add("系统", "%s · Windows %d.%d.%d · Python %s · frozen=%s" % (
            platform.platform(), wv.major, wv.minor, wv.build, platform.python_version(), FROZEN))
    except Exception:  # noqa: BLE001
        add("系统", platform.platform())
    add("管理员", str(is_admin()))
    # ---- Hardware inventory (same source as the Hardware Inventory panel; conclusions first, then raw probes)
    try:
        for ln in inventory_text(collect_inventory()).splitlines():
            lines.append("  " + ln)
    except Exception as e:  # noqa: BLE001
        add("硬件识别", "生成失败 %r" % e)
    lines.append("")
    lines.append("==== 以下为原始接口探测（供排查） ====")
    try:
        c = COLLECTOR.cpu
        add("处理器", "%s · %s 核 %s 线程 · vendor=%s" % (
            c.get("name"), c.get("physical"), c.get("logical"), c.get("vendor")))
    except Exception as e:  # noqa: BLE001
        add("处理器", "读取失败 %r" % e)

    # ---- DXGI (system GPU enumeration)
    try:
        ads = dxgi_adapters()
        add("DXGI", ("%d 个硬件适配器" % len(ads)) if ads else "未枚举到")
        for a in ads:
            add("", "  %s · vendor=0x%04X device=0x%04X 显存=%.0fMB 共享=%.0fMB" % (
                a["name"], a["vendor"], a["deviceId"], a["dedicatedMB"], a["sharedMB"]))
    except Exception as e:  # noqa: BLE001
        add("DXGI", "异常 %r" % e)

    # ---- PawnIO per-item raw probes
    add("PawnIO安装包", pawnio_setup_path() or "缺失")
    try:
        from pawnio_client import PawnIO
        try:
            dev = PawnIO(None)
            add("PawnIO设备", "打开成功")
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass
            base_ok = True
        except Exception as e:  # noqa: BLE001
            add("PawnIO设备", "打开失败：%s（code=%s → %s）" % (
                e, getattr(e, "code", None),
                describe_pawnio_reason(classify_pawnio_error(e))))
            base_ok = False
        if base_ok:
            for mod_name, smn in (("AMDFamily17.bin", 0x00059800), ("IntelMSR.bin", None)):
                path = os.path.join(BASE_DIR, "vendor", "pawnio", "modules", mod_name)
                try:
                    devm = PawnIO(path)
                    if smn is not None:
                        raw = devm.execute("ioctl_read_smn", [smn], 1)[0]
                        val = ((raw >> 21) & 0x7FF) * 0.125
                        if (raw & 0x80000) != 0 or (raw & 0x30000) == 0x30000:
                            val -= 49.0
                        unit = devm.execute("ioctl_read_msr", [0xC0010299], 1)[0]
                        en = devm.execute("ioctl_read_msr", [0xC001029B], 1)[0]
                        add(mod_name, "加载成功 · SMN 0x59800 raw=0x%08X → %.2f°C · MSR 0xC0010299=0x%X(ESU=%d) 0xC001029B=0x%X" % (
                            raw & 0xFFFFFFFF, val, unit & 0xFFFFFFFF, (unit >> 8) & 0x1F, en & 0xFFFFFFFF))
                    else:
                        raw = devm.execute("ioctl_read_msr", [0x1B1], 1)[0]
                        add(mod_name, "加载成功 · MSR 0x1B1=0x%X" % (raw & 0xFFFFFFFF))
                    devm.close()
                except Exception as e:  # noqa: BLE001
                    add(mod_name, "失败：%s（code=%s）" % (e, getattr(e, "code", None)))
    except Exception as e:  # noqa: BLE001
        add("PawnIO", "探测异常 %r" % e)

    # ---- ADL raw probes: enumeration mode / structs / per-adapter temperature return codes
    try:
        dll = ctypes.CDLL("atiadlxx.dll")
        add("ADL", "atiadlxx.dll 已加载")
        keep = []

        def _alloc(n):
            b = ctypes.create_string_buffer(int(n) + 16)
            keep.append(b)
            return ctypes.addressof(b)

        cb = AdlGpu.MALLOC_CB(_alloc)
        dll.ADL2_Main_Control_Create.argtypes = [AdlGpu.MALLOC_CB, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        dll.ADL2_Adapter_NumberOfAdapters_Get.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        ctx, n = None, 0
        for connected in (1, 0):
            c2 = ctypes.c_void_p()
            rc = dll.ADL2_Main_Control_Create(cb, connected, ctypes.byref(c2))
            num = ctypes.c_int(0)
            rc2 = dll.ADL2_Adapter_NumberOfAdapters_Get(c2, ctypes.byref(num)) if (rc == 0 and c2.value) else None
            add("", "Create(connected=%d) rc=%d · NumberOfAdapters rc=%s n=%s" % (
                connected, rc, rc2, num.value if rc2 == 0 else "-"))
            if rc == 0 and c2.value and rc2 == 0 and num.value > 0 and ctx is None:
                ctx, n = c2, min(num.value, 8)
        if ctx is not None:
            size = AdlGpu.ADAPTER_INFO_SIZE
            buf = ctypes.create_string_buffer(size * n)
            ctypes.c_int.from_buffer(buf, 0).value = size
            dll.ADL2_Adapter_AdapterInfo_Get.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
            rc = dll.ADL2_Adapter_AdapterInfo_Get(ctx, buf, size * n)
            names, vendors = {}, {}
            add("", "AdapterInfo_Get(size=%d) rc=%d" % (size, rc))
            if rc == 0:
                for i in range(n):
                    b = bytes(buf[i * size:(i + 1) * size])
                    vendors[i] = struct.unpack_from("<i", b, 276)[0]
                    names[i] = b[280:536].split(b"\0", 1)[0].decode("latin-1", "replace").strip()
            odn = getattr(dll, "ADL2_OverdriveN_Temperature_Get", None)
            if odn is not None:
                odn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
                odn.restype = ctypes.c_int
            od5 = getattr(dll, "ADL2_Overdrive5_Temperature_Get", None)
            if od5 is not None:
                od5.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
                od5.restype = ctypes.c_int
            for i in range(n):
                add("", "适配器 #%d：%s vendor=0x%04X" % (i, names.get(i) or "?", vendors.get(i, 0)))
                if odn is not None:
                    t = ctypes.c_int(0)
                    rc = odn(ctx, i, 0, ctypes.byref(t))
                    add("", "  OverdriveN Temp rc=%d value=%d" % (rc, t.value))
                if od5 is not None:
                    tb = (ctypes.c_int * 2)(8, 0)
                    rc = od5(ctx, i, 0, tb)
                    add("", "  Overdrive5 Temp rc=%d value=%d" % (rc, tb[1]))
            sup = getattr(dll, "ADL2_Adapter_PMLog_Support_Get", None)
            q = getattr(dll, "ADL2_New_QueryPMLogData_Get", None)
            add("", "PMLog: Support_Get=%s QueryPMLogData_Get=%s" % (sup is not None, q is not None))
            if sup is not None:
                sup.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_AdlPmlogSupport)]
                for i in range(n):
                    info = _AdlPmlogSupport()
                    rc = sup(ctx, i, ctypes.byref(info))
                    bits = [k for k in range(64) if info.sensors[k]] if rc == 0 else []
                    add("", "  PMLog 支持位图 #%d rc=%d bits=%s" % (i, rc, bits or "-"))
    except Exception as e:  # noqa: BLE001
        add("ADL", "探测异常 %r" % e)

    # ---- Current collector state
    try:
        info = COLLECTOR.info()
        add("采集器.gpu", json.dumps(info.get("gpu"), ensure_ascii=False))
        add("采集器.pawnio", json.dumps(info.get("pawnio"), ensure_ascii=False))
        add("采集器.fan", json.dumps(info.get("fan"), ensure_ascii=False))
        add("采集器.pdh", json.dumps(info.get("pdh"), ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        add("采集器", "读取异常 %r" % e)
    snap = COLLECTOR.get()
    if snap:
        add("当前快照", json.dumps({
            "cpu": {k: snap["cpu"].get(k) for k in ("temp", "load", "tempSource")},
            "gpu": {k: snap["gpu"].get(k) for k in ("name", "temp", "load", "provider", "integrated", "power")},
            "power": snap.get("power"),
        }, ensure_ascii=False))
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# HTTP service
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PCMonitor/2.0"

    def log_message(self, fmt, *args):  # Keep quiet; log errors only
        pass

    def _send(self, status, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False))

    def do_HEAD(self):
        self.do_GET()

    def _language_origin(self):
        port = self.server.server_address[1]
        host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
        if self.client_address[0] == "127.0.0.1" and self.headers.get("Host") == host:
            return f"http://{host}"
        return None

    def do_POST(self):
        # Close the connection if the request is rejected before consuming its body.
        self.close_connection = True
        if self.path != "/api/language":
            return self._json(404, {"error": "not found"})
        origin = self._language_origin()
        if origin is None or self.headers.get("Origin") != origin:
            return self._json(403, {"error": "local page required"})
        if self.headers.get_content_type() != "application/json":
            return self._json(415, {"error": "JSON required"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 128:
                return self._json(400, {"error": "invalid language request"})
            body = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            return self._json(400, {"error": "invalid language request"})
        lang = body.get("lang") if isinstance(body, dict) else None
        if lang not in LANGUAGE_CODES:
            return self._json(400, {"error": "unsupported language"})
        if not save_config({"lang": lang}):
            return self._json(500, {"error": "could not save language"})
        return self._json(200, {"lang": lang})

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html", "/pc-monitor-workbench.html"):
            try:
                with open(PAGE_FILE, "rb") as f:
                    data = f.read()
            except OSError:
                return self._send(500, "page not found on server", "text/plain; charset=utf-8")
            return self._send(200, data, "text/html; charset=utf-8")

        if path == "/api/language":
            origin = self._language_origin()
            if origin is None or self.headers.get("Origin") not in (None, origin):
                return self._json(403, {"error": "local page required"})
            return self._json(200, {"lang": shared_language()})

        if path == "/api/health":
            snap = COLLECTOR.get()
            return self._json(200, {
                "ok": True,
                "app": "pc-monitor-workbench",
                "source": "direct",
                "uptimeSec": int(time.time() - STARTED),
                "collector": COLLECTOR.info(),
                "lastSampleAgeMs": snap.get("ageMs") if snap else None,
                "stale": snap.get("stale") if snap else True,
                "lan": lan_addresses(),
            })

        if path == "/api/inventory":
            try:
                return self._json(200, collect_inventory())
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"ok": False, "error": str(e)})

        if path == "/api/sensors":
            snap = COLLECTOR.get()
            if snap is None:
                return self._json(503, {"ok": False, "error": "collector not ready"})
            return self._json(200, snap)

        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")

        return self._send(404, "Not Found", "text/plain; charset=utf-8")


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """Exclusive port binding: prevents duplicate binds and multiple instances on the same machine."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


def lan_addresses():
    ips = set()
    primary = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for target in ("10.255.255.255", "192.168.1.1"):
            try:
                s.connect((target, 1))  # UDP connect sends nothing; used only to pick a route
                ip = s.getsockname()[0]
                ips.add(ip)
                if primary is None:
                    primary = ip
            except OSError:
                pass
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass

    def _key(ip):
        try:
            parts = tuple(int(x) for x in ip.split("."))
        except ValueError:
            parts = (999, 999, 999, 999)
        return (0 if ip == primary else 1, parts)

    return sorted((ip for ip in ips if not ip.startswith("127.") and not ip.startswith("169.254.")), key=_key)


FIREWALL_RULE = "PC Monitor (PC-Monitor.exe)"


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def ensure_firewall():
    """Add/refresh the Windows Firewall inbound rule for the exe when running packaged (elevated). Returns True on success."""
    if not FROZEN:
        return False
    if not is_admin():
        print("[pc-monitor] firewall  : 未以管理员身份运行，跳过入站放行规则（其他设备打不开页面时可手动放行 %d 端口）" % PORT)
        return False
    exe = os.path.abspath(sys.executable)
    try:
        subprocess.run(
            ["netsh", "advfirewall", "firewall", "delete", "rule", "name=" + FIREWALL_RULE],
            capture_output=True, timeout=10,
        )
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "add", "rule", "name=" + FIREWALL_RULE,
             "dir=in", "action=allow", "program=" + exe, "enable=yes", "profile=any"],
            capture_output=True, timeout=10,
        )
        if r.returncode == 0:
            print("[pc-monitor] firewall  : 已放行入站（%s）" % exe)
            return True
        msg = (r.stdout or r.stderr or b"").decode("mbcs", "replace").strip()
        print("[pc-monitor] firewall  : 规则添加失败，可能需要在防火墙里手动放行 %s" % (msg or "err=%d" % r.returncode))
    except Exception as e:  # noqa: BLE001
        print("[pc-monitor] firewall  : 设置失败（%s），如其他设备打不开请在防火墙中放行" % e)
    return False


def _pause_if_tty():
    """When run interactively, pause the window before exiting on error so the message is readable; return immediately in non-interactive environments."""
    if not FROZEN:
        return
    try:
        if sys.stdin and sys.stdin.isatty():
            input("按回车键退出...")
    except Exception:
        pass


def _probe_running(port):
    """Probe an occupied port: if the owner is this monitoring service, return the /api/health payload, else None."""
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        return d if isinstance(d, dict) and d.get("app") == "pc-monitor-workbench" else None
    except Exception:
        return None


def _port_owner_pid(port):
    """Return the PID listening on the given TCP port; None if not found."""
    try:
        r = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, timeout=5)
        for line in (r.stdout or b"").decode("mbcs", "replace").splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[0].upper() == "TCP"
                    and parts[1].endswith(":%d" % port) and parts[3].upper() == "LISTENING"):
                return int(parts[4])
    except Exception:
        pass
    return None


def _bind_server(port=None, take_over=True):
    """Bind the port. If it is held by an old monitor instance and this process is elevated, stop the old instance and take over.
    With take_over=False only attempt an exclusive bind without stopping any process (used for hot port switching)."""
    port = PORT if port is None else int(port)
    try:
        return ExclusiveHTTPServer((HOST, port), Handler), None
    except OSError as e:
        err = e
    if take_over:
        h = _probe_running(port)
        if h and is_admin():
            pid = _port_owner_pid(port)
            if pid and pid != os.getpid():
                pawn = ((h.get("collector") or {}).get("pawnio") or {}).get("ok")
                print("[pc-monitor] 发现旧监控实例占用端口 %d（PID %d，PawnIO %s），正在结束并由本程序接管..."
                      % (port, pid, "已提权" if pawn else "未提权"))
                try:
                    subprocess.run(["taskkill", "/f", "/pid", str(pid)], capture_output=True, timeout=10)
                except Exception:
                    pass
                for _ in range(24):
                    time.sleep(0.25)
                    try:
                        return ExclusiveHTTPServer((HOST, port), Handler), None
                    except OSError as e:
                        err = e
    return None, (err, _probe_running(port))


def main():
    if FROZEN:
        try:
            ctypes.windll.kernel32.SetConsoleTitleW("PC 工况监控台 · 局域网服务")
        except Exception:
            pass
    lan = lan_addresses()
    ensure_firewall()
    COLLECTOR.start()
    httpd, fail = _bind_server()
    if httpd is None:
        e, h = fail
        print("")
        if h:
            pawn = ((h.get("collector") or {}).get("pawnio") or {}).get("ok")
            print("  检测到监控服务已经在运行（端口 %d）。" % PORT)
            print("  本机      http://127.0.0.1:%d/" % PORT)
            for ip in lan:
                print("  局域网    http://%s:%d/" % (ip, PORT))
            print("  PawnIO    %s" % ("已提权，CPU 温度 / 封装功耗可读" if pawn else "未提权，CPU 温度 / 封装功耗显示为 —"))
            print("  已为你打开监控页面；若要由本程序接管，请先关闭旧服务的窗口再运行本程序。")
            if FROZEN and not os.environ.get("PCMON_NO_BROWSER"):
                try:
                    webbrowser.open("http://127.0.0.1:%d/" % PORT)
                except Exception:
                    pass
            _pause_if_tty()
            return 0
        print("  [无法启动] 端口 %d 已被其他程序占用（%s）。" % (PORT, e))
        print("  请关闭占用该端口的程序，或在程序窗口里修改「服务端口」，或换一个端口运行： PC-Monitor.exe 8899")
        _pause_if_tty()
        return 1
    httpd.daemon_threads = True

    print("")
    print("  ============================================================")
    print("   PC 工况监控台 · 局域网服务已启动")
    print("  ------------------------------------------------------------")
    print("   本机访问    http://127.0.0.1:%d/" % PORT)
    for i, ip in enumerate(lan):
        tip = "    <-- 其他设备用这个地址（推荐）" if i == 0 else ""
        print("   局域网访问  http://%s:%d/%s" % (ip, PORT, tip))
    print("  ------------------------------------------------------------")
    info = COLLECTOR.info()
    print("   CPU         %s（%s 核 / %s 线程）" % (info["cpu"]["name"], info["cpu"]["physical"], info["cpu"]["logical"]))
    gi = info["gpu"]
    if gi["ok"]:
        if gi["integrated"]:
            gpu_note = "核显 · 无独立功耗，仅显示 CPU 功耗"
        elif gi.get("powerSupported"):
            gpu_note = "独显 · GPU 功耗可读"
        else:
            gpu_note = "独显 · 功耗接口未提供"
        gpu_line = "%s（%s，%s）" % (gi.get("name") or "GPU", gi.get("label") or "GPU 驱动", gpu_note)
    else:
        gpu_line = "未检测到可用的 AMD ADL / NVIDIA NVML（GPU 温度与功耗不可用）"
    print("   GPU         %s" % gpu_line)
    print("   PawnIO      %s" % ("已提权，CPU 温度 / 封装功耗可读" if info["pawnio"]["ok"] else "未提权（%s），CPU 温度 / 封装功耗显示为 —" % info["pawnio"]["error"]))
    print("   PDH         %s" % ("全部计数器可用" if not info["pdh"]["failed"] else "部分失败: %s" % info["pdh"]["failed"]))
    print("  ------------------------------------------------------------")
    print("   保持此窗口开启；按 Ctrl+C 或直接关闭窗口即可停止服务。")
    print("  ============================================================")
    print("")
    sys.stdout.flush()
    if FROZEN and not os.environ.get("PCMON_NO_BROWSER"):
        try:
            webbrowser.open("http://127.0.0.1:%d/" % PORT)
        except Exception:
            pass
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n[pc-monitor] bye")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
