#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compatibility self-tests: fake NVML / fake ADL dGPU cover NVIDIA, AMD dGPU and APU paths; real local ADL / Intel module exercise fallbacks."""
import http.client
import json
import struct
import sys
import tempfile
import threading
from unittest.mock import patch

from app import load_desktop_lang
import server as sv
import ui_i18n


class Fn:
    """Fake ctypes function that accepts argtypes/restype assignment."""

    def __init__(self, f):
        self.f = f

    def __call__(self, *a, **k):
        return self.f(*a, **k)


class FakeNvmlDll:
    def __init__(self, power_mw=123000, temp=67, fan=42, util=55, mem_util=31,
                 mem_total=8 << 30, mem_used=2 << 30, name=b"NVIDIA GeForce RTX 4070"):
        self.power_mw, self.temp, self.fan, self.util = power_mw, temp, fan, util
        self.mem_util, self.mem_total, self.mem_used, self.gname = mem_util, mem_total, mem_used, name
        self.nvmlInit_v2 = Fn(lambda: 0)
        self.nvmlShutdown = Fn(lambda: 0)
        self.nvmlErrorString = Fn(lambda rc: b"ok")
        self.nvmlDeviceGetCount_v2 = Fn(lambda p: (setattr(p._obj, "value", 2), 0)[1])
        self.nvmlDeviceGetHandleByIndex_v2 = Fn(lambda i, p: (setattr(p._obj, "value", 0x1000 + i), 0)[1])
        self.nvmlDeviceGetName = Fn(lambda h, buf, n: (setattr(buf, "value", self.gname), 0)[1])
        self.nvmlDeviceGetTemperature = Fn(lambda h, s, p: (setattr(p._obj, "value", self.temp), 0)[1])
        # Card 0 has no power support, card 1 does -> card 1 should be selected
        self.nvmlDeviceGetPowerUsage = Fn(
            lambda h, p: (setattr(p._obj, "value", self.power_mw), 0)[1]
            if (getattr(h, "value", h) == 0x1001) else -3)
        self.nvmlDeviceGetFanSpeed = Fn(lambda h, p: (setattr(p._obj, "value", self.fan), 0)[1])
        self.nvmlDeviceGetUtilizationRates = Fn(
            lambda h, p: (setattr(p._obj, "gpu", self.util), setattr(p._obj, "memory", self.mem_util), 0)[2])
        self.nvmlDeviceGetMemoryInfo = Fn(
            lambda h, p: (setattr(p._obj, "total", self.mem_total),
                          setattr(p._obj, "free", self.mem_total - self.mem_used),
                          setattr(p._obj, "used", self.mem_used), 0)[3])
        # 0=SM clock (core), 2=VRAM clock
        self.nvmlDeviceGetClockInfo = Fn(
            lambda h, kind, p: (setattr(p._obj, "value", 2610 if kind == 0 else 10501), 0)[1])


class FakeNvmlFail:
    ok = False
    name = None
    mem_total_mb = None
    last_error = "nvml.dll 未找到（未安装 NVIDIA 驱动）"

    def read(self):
        return {"temp": None, "power": None, "fanPct": None, "fanRpm": None,
                "load": None, "memUtil": None, "memUsedMB": None, "memTotalMB": None,
                "clockMhz": None, "memClockMhz": None}


class FakeAdl:
    def __init__(self, name, integrated, power_supported, power, source, temp=61.0, fan=1420,
                 core_clk=None, mem_clk=None, clk_src=None):
        self.ok = True
        self.adapter = 0
        self.gpu_name = name
        self.integrated = integrated
        self.power_supported = power_supported
        self.power_source = source if power is not None else None
        self.pmlog_error = None
        self.last_error = None
        self.clock_source = clk_src if (core_clk is not None or mem_clk is not None) else None
        self._r = {"temp": temp, "power": power, "fanRpm": fan, "fanPct": 38.0,
                   "clockMhz": core_clk, "memClockMhz": mem_clk, "clockSource": self.clock_source}

    def read(self):
        return dict(self._r)


def make_sensors(nvml, adl):
    g = sv.GpuSensors.__new__(sv.GpuSensors)
    g.nvml, g.adl = nvml, adl
    g.provider = "nvidia" if nvml.ok else ("amd" if adl.ok else None)
    return g


fails = []


def check(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + ((" -> " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


print("[1] NVML 解析（假 DLL：2 张卡，0 号无功耗，1 号有功耗）")
nv = sv.NvmlGpu(dll=FakeNvmlDll())
check("nvml.ok", nv.ok, nv.last_error)
check("选中支持功耗的卡", nv.name == "NVIDIA GeForce RTX 4070", nv.name)
r = nv.read()
check("温度 67", r["temp"] == 67.0, r["temp"])
check("功耗 mW->W = 123.0", r["power"] == 123.0, r["power"])
check("风扇 42%", r["fanPct"] == 42.0, r["fanPct"])
check("利用率 55 / 显存 31", r["load"] == 55.0 and r["memUtil"] == 31.0, (r["load"], r["memUtil"]))
check("显存 8GB / 已用 2GB", abs(r["memTotalMB"] - 8192) < 1 and abs(r["memUsedMB"] - 2048) < 1,
      (r["memTotalMB"], r["memUsedMB"]))
check("核心 2610 MHz / 显存 10501 MHz", r["clockMhz"] == 2610.0 and r["memClockMhz"] == 10501.0,
      (r["clockMhz"], r["memClockMhz"]))

print("[2] GpuSensors：NVIDIA 独显")
gs = make_sensors(nv, FakeAdl("AMD Radeon(TM) Graphics", True, False, None, None))
s = gs.sample()
check("provider nvidia", s["provider"] == "nvidia")
check("power 123 / source", s["power"] == 123.0 and s["powerSource"] == "NVIDIA NVML", (s["power"], s["powerSource"]))
check("integrated False", s["integrated"] is False)
check("NVIDIA 频率：2610 / 10501 MHz，来源 NVIDIA NVML",
      s["clockMhz"] == 2610.0 and s["memClockMhz"] == 10501.0 and s["clockSource"] == "NVIDIA NVML",
      (s["clockMhz"], s["memClockMhz"], s["clockSource"]))
info = gs.info()
check("info ok + powerSupported", info["ok"] and info["powerSupported"] and info["provider"] == "nvidia", info["provider"])
col = sv.DirectCollector.__new__(sv.DirectCollector)
col.gpu, col.primary_luid = gs, None
g = col._gpu({"gpu_mem": [], "gpu_util": []})
check("_gpu 输出功耗/风扇/独显标记",
      g["power"] == 123.0 and g["powerSource"] == "NVIDIA NVML" and g["integrated"] is False
      and g["fanPct"] == 42.0 and g["memTotalMB"] == 8192, g)
check("_gpu 输出核心/显存频率", g["clockMhz"] == 2610.0 and g["memClockMhz"] == 10501.0
      and g["clockSource"] == "NVIDIA NVML", (g["clockMhz"], g["memClockMhz"], g["clockSource"]))

print("[3] GpuSensors：AMD 独显（无 NVIDIA）")
adl = FakeAdl("AMD Radeon RX 7900 XTX", False, True, 245.0, "ASIC_POWER",
              core_clk=2400.0, mem_clk=2500.0, clk_src="AMD ADL PMLog")
gs = make_sensors(FakeNvmlFail(), adl)
s = gs.sample()
check("power 245 / ASIC_POWER", s["power"] == 245.0 and s["powerSource"] == "AMD ADL PMLog · ASIC_POWER",
      (s["power"], s["powerSource"]))
check("integrated False / fan 1420", s["integrated"] is False and s["fanRpm"] == 1420.0)
check("AMD 独显频率：2400 / 2500 MHz，来源 AMD ADL PMLog",
      s["clockMhz"] == 2400.0 and s["memClockMhz"] == 2500.0 and s["clockSource"] == "AMD ADL PMLog",
      (s["clockMhz"], s["memClockMhz"], s["clockSource"]))
col = sv.DirectCollector.__new__(sv.DirectCollector)
col.gpu, col.primary_luid = gs, None
g = col._gpu({"gpu_mem": [("pid_1_luid_0x00000001_0x00000002_phys_0_eng_0_engtype_3D", 12.0)],
              "gpu_util": [("pid_1_luid_0x00000001_0x00000002_phys_0_eng_0_engtype_3D", 33.0)]})
check("_gpu AMD 独显：功耗 245 / load 回退 PDH 33 / 风扇 1420",
      g["power"] == 245.0 and g["load"] == 33.0 and g["fanRpm"] == 1420.0 and g["integrated"] is False, g)

print("[4] GpuSensors：AMD 核显（APU）")
adl = FakeAdl("AMD Radeon(TM) Graphics", True, False, None, None,
              core_clk=400.0, mem_clk=1600.0, clk_src="AMD ADL PMLog")
gs = make_sensors(FakeNvmlFail(), adl)
s = gs.sample()
check("power None / integrated True / no source", s["power"] is None and s["integrated"] is True and s["powerSource"] is None)
check("APU：核心频率保留 400 MHz，显存频率强制为空（共享内存不冒充显存频率）",
      s["clockMhz"] == 400.0 and s["memClockMhz"] is None and s["clockSource"] == "AMD ADL PMLog",
      (s["clockMhz"], s["memClockMhz"], s["clockSource"]))
info = gs.info()
check("info ok, powerSupported False", info["ok"] and not info["powerSupported"], info["powerSupported"])

print("[5] 本机真实 ADL（APU）：不得采用 PMLog 缓冲里的 ASIC_POWER/GFX_POWER")
real_adl = sv.AdlGpu()
check("adl.ok", real_adl.ok, real_adl.last_error)
check("integrated True / power_supported False", real_adl.integrated is True and real_adl.power_supported is False,
      (real_adl.integrated, real_adl.power_supported))
rr = real_adl.read()
check("read(): power None, temp 有效, fan 不误报", rr["power"] is None and rr["temp"] is not None and rr["fanRpm"] is None, rr)
check("真实 ADL 核显：核心频率可读、显存频率恒为空",
      rr.get("clockMhz") is not None and rr.get("memClockMhz") is None and bool(rr.get("clockSource")),
      (rr.get("clockMhz"), rr.get("memClockMhz"), rr.get("clockSource")))

print("[6] 本机真实 NVML / Intel 模块：应优雅降级")
nv_real = sv.NvmlGpu()
check("nvml 不可用且给出原因", (not nv_real.ok) and bool(nv_real.last_error), nv_real.last_error)
intel = sv.PawnIoIntelCpu()
check("Intel 模块在 AMD 机上报错且不崩溃", (not intel.ok) and bool(intel.last_error), intel.last_error)
check("create_cpu_sensor 在 AMD 机选 AMD 类", isinstance(sv.create_cpu_sensor(), sv.PawnIoCpu))

print("[7] Intel CPU 公式（假 MSR 设备）")
intel = sv.PawnIoIntelCpu.__new__(sv.PawnIoIntelCpu)
intel.ok = True
intel.last_error = None
intel.temp = None
intel.power = None
intel._esu = 14
intel._tjmax = 100
intel._e_prev = None
intel._t_prev = None
energies = [1000, 1000 + int(40 * 0.5 * (1 << 14))]   # +40 W over 0.5 s


class FakeIntelDev:
    def execute(self, name, inputs=(), out_count=1):
        if name != "ioctl_read_msr":
            raise AssertionError(name)
        if inputs[0] == sv.PawnIoIntelCpu.MSR_PKG_THERM:
            return [32 << 16]                  # Digital readout 32 → 100 - 32 = 68 °C
        if inputs[0] == sv.PawnIoIntelCpu.MSR_PKG_ENERGY:
            return [energies.pop(0)]
        raise AssertionError(hex(inputs[0]))


intel._dev = FakeIntelDev()
clk = iter([1.0, 1.5, 2.0, 2.5])
orig_mono = sv.time.monotonic
sv.time.monotonic = lambda: next(clk, 9.0)
try:
    t1, p1 = intel.sample()
    t2, p2 = intel.sample()
finally:
    sv.time.monotonic = orig_mono
check("Intel 温度 = TjMax(100) - readout(32) = 68", t1 == 68.0 and t2 == 68.0, (t1, t2))
check("Intel 首拍无功耗，次拍 40 W", p1 is None and p2 == 40.0, (p1, p2))
check("kind == intel", intel.kind == "intel")

print("[8] ADL 核显/独显判定（假支持位图）")
import ctypes as _ct


def fake_adl(name, bits, support_ok=True):
    g = sv.AdlGpu.__new__(sv.AdlGpu)
    g.gpu_name, g.adapter, g.integrated = name, 0, None
    g.ctx = None
    g.power_supported, g._pmlog, g.pmlog_error, g.last_error = False, False, None, None
    g._query_fn = None

    class FakeDll:
        pass

    def _sup(ctx, adapter, info_ptr):
        if not support_ok:
            return -8
        obj = info_ptr._obj
        for b in bits:
            obj.sensors[b] = 1
        return 0

    g.dll = FakeDll()
    g.dll.ADL2_New_QueryPMLogData_Get = Fn(lambda *a: 0)
    g.dll.ADL2_Adapter_PMLog_Support_Get = Fn(_sup)
    g._init_pmlog()
    return g


g = fake_adl("AMD Radeon(TM) Graphics", range(0, 22))
check("APU 位图 0-21 → 核显，不读功耗", g.integrated is True and g.power_supported is False, (g.integrated, g.power_supported))
g = fake_adl("AMD Radeon RX 7900 XTX", range(0, 42))
check("独显位图含 23/30 → 独显，可读功耗", g.integrated is False and g.power_supported is True, (g.integrated, g.power_supported))
g = fake_adl("AMD Radeon(TM) 780M", range(0, 42))
check("核显名称 780M 即使位图含 30 → 仍按核显处理", g.integrated is True and g.power_supported is False, (g.integrated, g.power_supported))
g = fake_adl("AMD Radeon Pro W6800", [0, 23, 30])
check("Radeon Pro W6800 → 独显", g.integrated is False and g.power_supported is True, (g.integrated, g.power_supported))
g = fake_adl("AMD Radeon(TM) Graphics", [], support_ok=False)
check("支持位图查询失败 + 核显名 → 按名称判核显", g.integrated is True and g.power_supported is False, (g.integrated, g.power_supported))
g = fake_adl("AMD Radeon RX 6800 XT", [], support_ok=False)
check("支持位图查询失败 + RX 名 → 按名称判独显可读功耗", g.integrated is False and g.power_supported is True, (g.integrated, g.power_supported))

print("[9] CPU 厂商分流")
orig_vendor, orig_amd, orig_intel = sv.cpu_vendor, sv.PawnIoCpu, sv.PawnIoIntelCpu
try:
    sv.cpu_vendor = lambda: "intel"
    sv.PawnIoIntelCpu = lambda: type("Dummy", (), {"ok": True, "kind": "intel"})()
    check("vendor=intel → Intel 类", getattr(sv.create_cpu_sensor(), "kind", "") == "intel")
    sv.cpu_vendor = lambda: "amd"
    sv.PawnIoCpu = lambda: type("Dummy", (), {"ok": True, "kind": "amd"})()
    check("vendor=amd → AMD 类", getattr(sv.create_cpu_sensor(), "kind", "") == "amd")
finally:
    sv.cpu_vendor, sv.PawnIoCpu, sv.PawnIoIntelCpu = orig_vendor, orig_amd, orig_intel

print("[10] 硬件识别清单（/api/inventory）")


class _StubCollector:
    def __init__(self, info, snap, kind="amd"):
        self._info, self._snap = info, snap
        self.cpu = {"name": "AMD Ryzen 9 5950X 16-Core Processor", "physical": 16, "logical": 32, "vendor": kind}

    def info(self):
        return self._info

    def get(self):
        return self._snap


def _inv(info, snap, kind="amd", admin=True, ads=None, memhw=None, disk_temp="default"):
    orig = (sv.COLLECTOR, sv.is_admin, sv.dxgi_adapters, sv.storage_devices, sv.dmi_info,
            sv.memory_hardware, sv.read_disk_temperature)
    sv.COLLECTOR = _StubCollector(info, snap, kind)
    sv.is_admin = lambda: admin
    sv.dxgi_adapters = lambda: ads if ads is not None else []
    sv.storage_devices = lambda: [{"index": 1, "model": "Samsung SSD 980 PRO 1TB", "bus": "NVMe", "system": True}]
    sv.dmi_info = lambda: {"boardVendor": "MSI", "boardProduct": "MEG X570 ACE (MS-7C35)",
                           "biosVendor": "AMI", "biosVersion": "1.F0", "biosDate": "01/01/2024"}
    sv.memory_hardware = lambda: (memhw if memhw is not None else {})
    if disk_temp == "default":
        sv.read_disk_temperature = lambda idx, bus=None: {"temp": 43.0, "source": "系统存储接口（温度属性）"}
    else:
        sv.read_disk_temperature = lambda idx, bus=None: disk_temp
    try:
        return sv.collect_inventory()
    finally:
        (sv.COLLECTOR, sv.is_admin, sv.dxgi_adapters, sv.storage_devices, sv.dmi_info,
         sv.memory_hardware, sv.read_disk_temperature) = orig


def _rows(inv):
    out = {}
    for grp in inv["groups"]:
        for row in grp["rows"]:
            out.setdefault(row["k"], row)
    return out


_POK = {"ok": True, "kind": "amd", "error": None, "code": None, "reason": None, "admin": True}
_PBAD = {"ok": False, "kind": "amd", "error": "cannot open", "code": 2, "reason": "no_driver", "admin": False}
_GPUNV = {"ok": True, "provider": "nvidia", "name": "NVIDIA GeForce RTX 4070", "integrated": False,
          "powerSupported": True, "adl": {"ok": False, "error": "atiadlxx.dll 未找到"},
          "nvml": {"ok": True, "gpu": "NVIDIA GeForce RTX 4070", "error": None}}
_GPUAMD = {"ok": True, "provider": "amd", "name": "AMD Radeon RX 560 Series", "integrated": False,
           "powerSupported": True, "adl": {"ok": True, "adapter": 0, "error": None, "adapterCount": 1,
                                           "tempMethod": "OverdriveN"}, "nvml": {"ok": False, "error": "x"}}
_GPUAPU = {"ok": True, "provider": "amd", "name": "AMD Radeon(TM) Graphics", "integrated": True,
           "powerSupported": False, "adl": {"ok": True, "adapter": 0, "error": None, "adapterCount": 1,
                                            "tempMethod": "OverdriveN"}, "nvml": {"ok": False, "error": "x"}}
_PDH = {"ok": True, "failed": {}}

# A. NVIDIA dGPU + admin + PawnIO ready
info = {"pdh": _PDH, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"], "pawnio": _POK, "cpu": {}, "errors": {}}
snap = {"cpu": {"temp": 62.5}, "gpu": {"temp": 51.0, "power": 124.0, "powerSource": "NVIDIA NVML",
                                             "clockMhz": 2610.0, "memClockMhz": 10501.0, "clockSource": "NVIDIA NVML"},
        "power": {"cpu": 88.0, "gpu": 124.0, "total": 212.0}}
inv = _inv(info, snap, admin=True, ads=[{"name": "NVIDIA GeForce RTX 4070", "vendor": 0x10DE, "deviceId": 0x2786,
                                          "dedicatedMB": 12288.0}])
R = _rows(inv)
check("A 全部就绪", inv["summary"] == "全部就绪" and inv["issues"] == 0, (inv["summary"], inv["issues"]))
check("A 处理器/主板/BIOS 行", R["处理器"]["s"] == "ok" and "16 核 32 线程" in R["处理器"]["v"]
      and "MEG X570 ACE" in R["主板"]["v"] and "1.F0" in R["BIOS"]["v"], R["主板"]["v"])
check("A 显卡行：独显 + PCI ID", "独显" in R["显卡"]["v"] and "10DE:2786" in R["显卡"]["v"], R["显卡"]["v"])
check("A CPU 温度/功耗可读（不暴露内核驱动名）", R["CPU 温度"]["s"] == "ok" and "62.5" in R["CPU 温度"]["v"]
      and "AMD SMN 0x59800" in R["CPU 温度"]["v"] and R["CPU 功耗"]["s"] == "ok" and "88.0" in R["CPU 功耗"]["v"]
      and not any(k in sv.inventory_text(inv) for k in ("PawnIO", "AMDFamily17", "IntelMSR")),
      R["CPU 温度"]["v"])
check("A GPU 温度/功耗（NVML）", R["GPU 温度"]["s"] == "ok" and "NVIDIA NVML" in R["GPU 温度"]["v"]
      and "51.0" in R["GPU 温度"]["v"] and R["GPU 功耗"]["s"] == "ok" and "NVIDIA NVML" in R["GPU 功耗"]["v"],
      R["GPU 功耗"]["v"])
check("A GPU 频率/显存频率（NVML）", R["GPU 频率"]["s"] == "ok" and "NVIDIA NVML" in R["GPU 频率"]["v"]
      and "2610 MHz" in R["GPU 频率"]["v"] and R["显存频率"]["s"] == "ok" and "10501 MHz" in R["显存频率"]["v"],
      (R["GPU 频率"]["v"], R["显存频率"]["v"]))
check("A 权限/内核驱动就绪", R["权限"]["s"] == "ok" and R["内核驱动"]["s"] == "ok" and "已就绪" in R["内核驱动"]["v"],
      R["内核驱动"]["v"])
check("A 诊断文本含同源清单", "硬件识别：" in sv.inventory_text(inv) and "[数据通道]" in sv.inventory_text(inv))

# B. AMD dGPU (RX 560): ADL PMLog power
info = {"pdh": _PDH, "gpu": _GPUAMD, "adl": _GPUAMD["adl"], "nvml": _GPUAMD["nvml"], "pawnio": _POK, "cpu": {}, "errors": {}}
snap = {"cpu": {"temp": 70.0}, "gpu": {"temp": 58.0, "power": 75.0, "powerSource": "ADL PMLog · ASIC_POWER",
                                             "clockMhz": 1200.0, "memClockMhz": 1750.0, "clockSource": "AMD ADL PMLog"},
        "power": {"cpu": 90.0, "gpu": 75.0, "total": 165.0}}
inv = _inv(info, snap, admin=True, ads=[{"name": "AMD Radeon RX 560 Series", "vendor": 0x1002, "deviceId": 0x67FF,
                                          "dedicatedMB": 4096.0}])
R = _rows(inv)
check("B RX 560 判为独显", "独显" in R["显卡"]["v"] and "1002:67FF" in R["显卡"]["v"], R["显卡"]["v"])
check("B GPU 功耗 = ADL PMLog · ASIC_POWER", R["GPU 功耗"]["s"] == "ok" and "ADL PMLog" in R["GPU 功耗"]["v"]
      and "ASIC_POWER" in R["GPU 功耗"]["v"], R["GPU 功耗"]["v"])
check("B RX 560 频率/显存频率（AMD ADL PMLog）", R["GPU 频率"]["s"] == "ok" and "1200 MHz" in R["GPU 频率"]["v"]
      and "AMD ADL PMLog" in R["GPU 频率"]["v"] and R["显存频率"]["s"] == "ok" and "1750 MHz" in R["显存频率"]["v"],
      (R["GPU 频率"]["v"], R["显存频率"]["v"]))
check("B 全部就绪", inv["summary"] == "全部就绪", inv["summary"])

# C. iGPU (APU) + standard user + driver not installed
info = {"pdh": _PDH, "gpu": _GPUAPU, "adl": _GPUAPU["adl"], "nvml": _GPUAPU["nvml"], "pawnio": _PBAD, "cpu": {}, "errors": {}}
snap = {"cpu": {"temp": None}, "gpu": {"temp": 48.0}, "power": {"cpu": None, "gpu": None, "total": None}}
inv = _inv(info, snap, admin=False, ads=[{"name": "AMD Radeon(TM) Graphics", "vendor": 0x1002, "deviceId": 0x1638,
                                          "dedicatedMB": 512.0}])
R = _rows(inv)
check("C APU：显卡行标核显", "核显" in R["显卡"]["v"], R["显卡"]["v"])
check("C APU：GPU 功耗为不适用（不伪造）", R["GPU 功耗"]["s"] == "na" and "核显" in R["GPU 功耗"]["v"], R["GPU 功耗"])
check("C APU：显存频率为不适用并说明共享内存；核心频率缺省同样不标红",
      R["显存频率"]["s"] == "na" and "共享" in R["显存频率"]["v"] and R["GPU 频率"]["s"] == "na",
      (R["GPU 频率"], R["显存频率"]))
check("C 缺驱动：CPU 温度标红并给出安装提示", R["CPU 温度"]["s"] == "bad" and "err=2" in R["CPU 温度"]["v"]
      and "自动安装" in R["CPU 温度"]["v"] and "PawnIO" not in R["CPU 温度"]["v"], R["CPU 温度"]["v"])
check("C 标准用户：权限行标红", R["权限"]["s"] == "bad" and "标准用户" in R["权限"]["v"])
check("C 有待处理项统计", inv["issues"] >= 3 and inv["summary"].endswith("项需处理"), (inv["issues"], inv["summary"]))

# D. GPU unidentified (AMD adapter exists but ADL failed)
info = {"pdh": _PDH, "gpu": {"ok": False, "provider": None, "nvml": {"ok": False, "error": "nvml.dll 未找到"},
                             "adl": {"ok": False, "error": "ADL 初始化失败", "adapterCount": 0, "tempMethod": None}},
        "adl": {}, "nvml": {}, "pawnio": _POK, "cpu": {}, "errors": {}}
inv = _inv(info, {"cpu": {"temp": 60.0}, "gpu": {}, "power": {"cpu": 50.0}}, admin=True,
           ads=[{"name": "AMD Radeon RX 560 Series", "vendor": 0x1002, "deviceId": 0x67FF, "dedicatedMB": 4096.0}])
R = _rows(inv)
check("D GPU 未识别：标红 + 原因 + 重试提示", R["GPU 温度"]["s"] == "bad" and "ADL 初始化失败" in R["GPU 温度"]["v"]
      and "重新检测" in R["GPU 温度"]["v"], R["GPU 温度"]["v"])

# E. Intel GPU only: no temperature/power, marked not applicable
info = {"pdh": _PDH, "gpu": {"ok": False, "provider": None, "nvml": {"ok": False, "error": "x"},
                             "adl": {"ok": False, "error": "atiadlxx.dll 未找到"}},
        "adl": {}, "nvml": {}, "pawnio": _POK, "cpu": {}, "errors": {}}
inv = _inv(info, {"cpu": {"temp": 60.0}, "gpu": {}, "power": {"cpu": 50.0}}, admin=True,
           ads=[{"name": "Intel(R) UHD Graphics 770", "vendor": 0x8086, "deviceId": 0x4680, "dedicatedMB": 128.0}])
R = _rows(inv)
check("E Intel 显卡：标为不适用并说明未接 IGCL", R["GPU 温度"]["s"] == "na" and "IGCL" in R["GPU 温度"]["v"],
      R["GPU 温度"])

# F. PDH partial counter failure / Intel CPU source text
info = {"pdh": {"ok": True, "failed": {"gpu_util": "no data"}}, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"],
        "pawnio": {"ok": True, "kind": "intel", "error": None, "code": None, "reason": None}, "cpu": {}, "errors": {}}
inv = _inv(info, {"cpu": {"temp": 55.0}, "gpu": {"temp": 50.0, "clockMhz": 2610.0, "memClockMhz": 10501.0,
                                                  "clockSource": "NVIDIA NVML"}, "power": {"cpu": 45.0}},
           kind="intel", admin=True)
R = _rows(inv)
check("F PDH 部分失败 → warn 且列出计数器", R["系统计数器"]["s"] == "warn" and "gpu_util" in R["系统计数器"]["v"],
      R["系统计数器"]["v"])
check("F Intel 来源：Intel MSR / RAPL（不暴露模块名）", "Intel MSR 0x1B1" in R["CPU 温度"]["v"]
      and "IntelMSR" not in R["CPU 温度"]["v"] and "RAPL" in R["CPU 功耗"]["v"]
      and "PawnIO" not in R["内核驱动"]["v"], R["CPU 温度"]["v"])


print("[11] 主硬盘温度 / 内存频率")
# --- Temperature descriptor (STORAGE_TEMPERATURE_DATA_DESCRIPTOR)
_hdr = struct.pack("<IIhhHH", 40, 24 + 2 * 16, 255, 110, 2, 0) + b"\0" * 8
_e0 = struct.pack("<Hhhh", 0, 47, 100, -40) + b"\0" * 8
_e1 = struct.pack("<Hhhh", 1, 62, -274, -32768) + b"\0" * 8
_e2 = struct.pack("<Hhhh", 2, 55, 100, -40) + b"\0" * 8
check("描述符：优先取 Index 0 复合温度", sv._parse_temp_descriptor(_hdr + _e0 + _e1) == 47.0,
      sv._parse_temp_descriptor(_hdr + _e0 + _e1))
check("描述符：无 Index 0 时取首个合法传感器", sv._parse_temp_descriptor(_hdr + _e2 + _e1) == 55.0,
      sv._parse_temp_descriptor(_hdr + _e2 + _e1))
check("描述符：空/全零数据 → None", sv._parse_temp_descriptor(b"") is None
      and sv._parse_temp_descriptor(_hdr + b"\0" * 16 + b"\0" * 16) is None)

# --- SMBIOS Type 17 (memory module specs)
def _type17(size_mb=16384, mtype=0x1A, speed=3200, cfg=3200):
    b = bytearray(92)
    b[0] = 17
    b[1] = 92
    struct.pack_into("<H", b, 0x0C, size_mb)
    b[0x12] = mtype
    struct.pack_into("<H", b, 0x15, speed)
    struct.pack_into("<H", b, 0x20, cfg)
    b[0x10] = 1
    b[0x11] = 2
    b[0x17] = 3
    b[0x1A] = 4
    return bytes(b) + b"DIMM 0\0P0 CHANNEL A\0Unknown\0ABCD-16G\0\0"


_smb = sv._parse_smbios(b"\0" * 8 + _type17() + _type17(mtype=0x22, speed=5600, cfg=4800))
_mods = _smb.get("memModules") or []
check("SMBIOS：两条内存合并类型/频率/容量", len(_mods) == 2 and _smb.get("memTotalGB") == 32.0
      and _smb.get("memFreqMhz") in (3200, 4800) and _smb.get("memType") in ("DDR4", "DDR5"), _smb)
check("SMBIOS：未知厂商清空、部件号保留", _mods and _mods[0]["manufacturer"] == "" and _mods[0]["part"] == "ABCD-16G"
      and _mods[0]["sizeMB"] == 16384 and _mods[0]["configured"] == 3200, _mods[:1])

_smb1 = sv._parse_smbios(b"\0" * 8 + _type17() + _type17())
_saved = dict(sv._MEM_HW_CACHE)
_orig_dmi = sv.dmi_info
try:
    sv._MEM_HW_CACHE.clear()
    sv.dmi_info = lambda: _smb1
    _hw = dict(sv.memory_hardware())
finally:
    sv.dmi_info = _orig_dmi
    sv._MEM_HW_CACHE.clear()
    sv._MEM_HW_CACHE.update(_saved)
check("memory_hardware：DDR4-3200 · 2×16 GB", _hw.get("label") == "DDR4-3200 · 2×16 GB" and _hw.get("count") == 2
      and _hw.get("freqMhz") == 3200, _hw.get("label"))

# --- Inventory: memory clock / main disk + disk temperature
inv = _inv({"pdh": _PDH, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"], "pawnio": _POK, "cpu": {}, "errors": {}},
           {"cpu": {"temp": 60.0}, "gpu": {"temp": 50.0, "clockMhz": 2610.0, "memClockMhz": 10501.0,
                                            "clockSource": "NVIDIA NVML"},
            "power": {"cpu": 80.0, "gpu": 120.0, "total": 200.0}},
           memhw={"label": "DDR4-3200 · 2×16 GB", "type": "DDR4", "freqMhz": 3200, "count": 2},
           disk_temp={"temp": 43.0, "source": "系统存储接口（温度属性）"})
R = _rows(inv)
check("清单：内存行带频率规格", "DDR4-3200" in R["内存"]["v"] and "2×16 GB" in R["内存"]["v"], R["内存"]["v"])
check("清单：主硬盘行带标记与温度", "主硬盘" in R["磁盘"]["v"] and "43.0 °C" in R["磁盘"]["v"], R["磁盘"]["v"])
check("清单：数据通道磁盘温度行", R.get("磁盘温度", {}).get("s") == "ok" and "43.0" in R["磁盘温度"]["v"], R.get("磁盘温度"))
inv2 = _inv({"pdh": _PDH, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"], "pawnio": _POK, "cpu": {}, "errors": {}},
            {"cpu": {"temp": 60.0}, "gpu": {"temp": 50.0, "clockMhz": 2610.0, "memClockMhz": 10501.0,
                                             "clockSource": "NVIDIA NVML"},
             "power": {"cpu": 80.0, "gpu": 120.0, "total": 200.0}},
            ads=[{"name": "NVIDIA GeForce RTX 4070", "vendor": 0x10DE, "deviceId": 0x2786, "dedicatedMB": 12288.0}],
            disk_temp=None)
R2 = _rows(inv2)
_bad = [(r["k"], r["s"], r["v"]) for g in inv2["groups"] for r in g["rows"] if r["s"] in ("warn", "bad")]
check("清单：磁盘温度读不到 → na 不计入待处理", R2["磁盘温度"]["s"] == "na" and inv2["issues"] == 0, (inv2["issues"], _bad))

inv3 = _inv({"pdh": _PDH, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"], "pawnio": _POK, "cpu": {}, "errors": {}},
            {"cpu": {"temp": 60.0}, "gpu": {"temp": 50.0}, "power": {"cpu": 80.0, "gpu": 120.0, "total": 200.0}},
            ads=[{"name": "NVIDIA GeForce RTX 4070", "vendor": 0x10DE, "deviceId": 0x2786, "dedicatedMB": 12288.0}])
R3 = _rows(inv3)
check("清单：独显读不到频率 → warn（非 APU 应有频率）",
      R3["GPU 频率"]["s"] == "warn" and R3["显存频率"]["s"] == "warn"
      and "未返回" in R3["GPU 频率"]["v"], (R3["GPU 频率"], R3["显存频率"]))


print("[12] CPU 风扇转速（Super I/O 假设备）")


class FakeLpcDev:
    """Simulate LpcIO.bin: Nuvoton banked / eSIO and ITE Super I/O config sequences + runtime registers.

    Matches the real module: ioctl_pio_inb/outb allow only config ports (0x2E/0x2F or 0x4E/0x4F) and BARs
    registered by ioctl_find_bars (8-byte windows); accessing HWM ports without find_bars fails like the real module.
    """

    def __init__(self, chip="nct6793", values=(1080, 0x1FFF, 0x1FFF), base=0x0A00, chip_slot=0):
        self.chip, self.values, self.base, self.chip_slot = chip, list(values), base, chip_slot
        self.slot = 0
        self.cfg = {0x2E: False, 0x4E: False}
        self.seq = {}
        self.ldn = 0
        self.lock = 0x10
        self.last_idx = None
        self.bank = 0
        self.it_bank = 0
        self.esio_page = None
        self.bars = set()
        self.find_bars_calls = 0

    def execute(self, name, inputs=(), out_count=0):
        if name == "ioctl_select_slot":
            self.slot = inputs[0]
            self.bars = set()
            return []
        if name == "ioctl_find_bars":
            rp = self._rp()
            if not self.cfg[rp] or self._ids()[0] == 0xFF:
                raise FakeLpcErr("find_bars: chip not in config mode")
            self.bars = {self.base & 0xFFF8}
            self.find_bars_calls += 1
            return []
        if name == "ioctl_pio_outb":
            self._pio_out(inputs[0], inputs[1] & 0xFF)
            return []
        if name == "ioctl_pio_inb":
            return [self._pio_in(inputs[0])]
        if name == "ioctl_superio_inb":
            return [self._sio_in(inputs[0] & 0xFF)]
        if name == "ioctl_superio_outb":
            self._sio_out(inputs[0] & 0xFF, inputs[1] & 0xFF)
            return []
        raise AssertionError(name)

    # ---- Config space ----
    def _rp(self):
        return 0x2E if self.slot == 0 else 0x4E

    def _present(self):
        return self.slot == self.chip_slot

    def _ids(self):
        if not self._present():
            return (0xFF, 0xFF)
        return {"nct6793": (0xD1, 0x21), "nct6687": (0xD5, 0x92), "it8688": (0x86, 0x88),
                "it8772": (0x87, 0x72)}.get(self.chip, (0xFF, 0xFF))

    def _allowed(self, port):
        rp = self._rp()
        if port in (rp, rp + 1):
            return True
        return (port & 0xFFF8) in self.bars

    def _sio_in(self, reg):
        rp = self._rp()
        if not self.cfg[rp] or not self._present():
            return 0xFF
        cid, rev = self._ids()
        if reg == 0x20:
            return cid
        if reg == 0x21:
            return rev
        if reg == 0x28:
            return self.lock
        if reg == 0x07:
            return self.ldn
        if reg == 0x60 and self.ldn in (0x0B, 0x04):
            return (self.base >> 8) & 0xFF
        if reg == 0x61 and self.ldn in (0x0B, 0x04):
            return self.base & 0xFF
        return 0x00

    def _sio_out(self, reg, val):
        rp = self._rp()
        if not self.cfg[rp] or not self._present():
            return
        if reg == 0x07:
            self.ldn = val
        elif reg == 0x28:
            self.lock = val

    # ---- Ports ----
    def _pio_out(self, port, val):
        if not self._allowed(port):
            raise FakeLpcErr("port %#06x denied: ioctl_find_bars not called" % port)
        if port in (0x2F, 0x4F):
            return
        if port in (0x2E, 0x4E):
            if not self._present():
                return
            seq = self.seq.setdefault(port, [])
            seq.append(val)
            last = seq[-4:]
            if self.chip in ("nct6793", "nct6687"):
                if last[-2:] == [0x87, 0x87]:
                    self.cfg[port] = True
                elif val == 0xAA:
                    self.cfg[port] = False
            elif self.chip in ("it8688", "it8772"):
                # 0x2E enters with 55/55; the second chip at 0x4E writes AA as the last byte per the datasheet
                if last[:3] == [0x87, 0x01, 0x55] and last[3] in (0x55, 0xAA):
                    self.cfg[port] = True
                elif val == 0x02:
                    self.cfg[port] = False
            return
        if self.chip in ("nct6793", "it8688", "it8772", "nct6687") and port == self.base + 5:
            self.last_idx = val
            return
        if self.chip == "nct6793" and port == self.base + 6:
            if self.last_idx == 0x4E:
                self.bank = val
            return
        if self.chip == "nct6687" and port == self.base + 4:
            self.esio_page = None if val == 0xFF else val
            return
        if self.chip in ("it8688", "it8772") and port == self.base + 6:
            if self.last_idx == 0x06:
                self.it_bank = val
            return
        raise AssertionError("unexpected write %#x=%#x (%s)" % (port, val, self.chip))

    def _pio_in(self, port):
        if not self._allowed(port):
            raise FakeLpcErr("port %#06x denied: ioctl_find_bars not called" % port)
        if not self._present():
            return 0xFF
        if self.chip == "nct6687" and port == self.base + 4:
            return 0xFF
        if self.chip == "nct6793" and port == self.base + 6 and self.bank == 0x04:
            for i in range(3):
                v = self.values[i]
                if self.last_idx == 0xB0 + 2 * i:
                    return (v >> 5) & 0xFF
                if self.last_idx == 0xB1 + 2 * i:
                    return v & 0x1F
        if self.chip == "nct6687" and port == self.base + 6 and self.esio_page == 0x01:
            for i in range(3):
                v = self.values[i] & 0xFFFF
                if self.last_idx == 0x40 + 2 * i:
                    return (v >> 8) & 0xFF
                if self.last_idx == 0x41 + 2 * i:
                    return v & 0xFF
        if self.chip in ("it8688", "it8772") and port == self.base + 6:
            for i in range(3):
                v = self.values[i] & 0xFFFF
                if self.last_idx == (0x0D, 0x0E, 0x0F)[i]:
                    return v & 0xFF
                if self.last_idx == (0x18, 0x19, 0x1A)[i]:
                    return (v >> 8) & 0xFF
            if self.last_idx == 0x06:
                return 0x00
            if self.last_idx == 0x0C:
                return 0x00
        return 0xFF


class FakeLpcErr(Exception):
    code = 5

    def execute(self, *a, **k):
        raise FakeLpcErr("cannot open device")


_dev = FakeLpcDev("nct6793", (1080, 0x1FFF, 0x1FFF))
fan = sv.CpuFanSensor(dev=_dev)
fi = fan.info()
check("NCT6793D 识别成功", fan.ok and fi["chip"] == "Nuvoton NCT6793D" and fi["source"] == "Super I/O · Nuvoton NCT6793D", fi)
check("13 位计数 1080 → 1250 RPM（通道 #1）", fan.sample() == 1250.0 and fan.channel == 0
      and fi["channelLabel"] == "通道 #1", (fan.rpm, fan.channel, fi["channelLabel"]))
check("配置阶段解除 HWM I/O 空间锁（0x28 的 0x10 位已清）", _dev.lock == 0x00, hex(_dev.lock))
check("配置阶段调用 ioctl_find_bars 放行 HWM 端口（否则 LpcIO 模块拒绝 pio 访问）", _dev.find_bars_calls == 1, _dev.find_bars_calls)

fan = sv.CpuFanSensor(dev=FakeLpcDev("nct6793", (0x1FFF, 576, 0x1FFF)))
check("通道 0 为 0（未接）→ 顺延到通道 1（2344 RPM）", fan.sample() == 2344.0 and fan.channel == 1,
      (fan.rpm, fan.channel))

fan = sv.CpuFanSensor(dev=FakeLpcDev("nct6687", (1200, 0, 0)))
check("NCT6687D eSIO：0x140 的 16 位 RPM 直读 = 1200", fan.ok and fan.sample() == 1200.0
      and fan.chip == "Nuvoton NCT6687D" and fan.bus == "esio", (fan.chip, fan.rpm))

fan = sv.CpuFanSensor(dev=FakeLpcDev("it8688", (540, 0, 0)))
check("IT8688E：16 位计数 540 → 1250 RPM", fan.ok and fan.sample() == 1250.0 and fan.chip == "ITE IT8688E",
      (fan.chip, fan.rpm, fan.last_error))

_itdev = FakeLpcDev("it8772", (0, 238, 284))
fan = sv.CpuFanSensor(dev=_itdev)
fi = fan.info()
check("IT8772E/F 识别 + find_bars 放行", fan.ok and fan.chip == "ITE IT8772E/F" and _itdev.find_bars_calls == 1,
      (fan.chip, fan.last_error, _itdev.find_bars_calls))
check("IT8772E/F：通道 0 空 → 顺延通道 1，238 计数 → 2836 RPM（AIDA64 Chassis）",
      fan.sample() == 2836.0 and fan.channel == 1, (fan.rpm, fan.channel))
check("info().channels 带出各通道原始读数（2836 / 2377）",
      [round(r["rpm"]) for r in fi["channels"] if r["rpm"]] == [2836, 2377], fi["channels"])

fan = sv.CpuFanSensor(dev_factory=lambda: FakeLpcDev("it8772", (238, 0, 0), chip_slot=1))
check("芯片在 0x4E（slot 1）也能探测到并读出主风扇", fan.ok and fan.slot == 1 and fan.sample() == 2836.0
      and fan.chip == "ITE IT8772E/F", (fan.chip, fan.slot, fan.rpm, fan.last_error))

fan = sv.CpuFanSensor(dev=FakeLpcDev("nct6793", (0x1FFF, 0x1FFF, 0x1FFF)))
check("全部通道为 0 → rpm None，note 说明 0 RPM", fan.ok and fan.sample() is None
      and "0 RPM" in (fan.note() or ""), fan.note())

fan = sv.CpuFanSensor(dev=FakeLpcDev("none"))
fi = fan.info()
check("无 Super I/O → no_superio（na 不伪造）", (not fan.ok) and fan.reason == "no_superio"
      and "未检测到主板 Super I/O" in (fi["note"] or ""), (fan.reason, fi["note"]))

fan = sv.CpuFanSensor(dev=FakeLpcErr())
check("设备打不开（err=5）→ 归类 not_admin", (not fan.ok) and fan.reason == "not_admin"
      and "管理员" in (fan.note() or ""), (fan.reason, fan.last_error))

real_fan = sv.CpuFanSensor()
check("本机真实探测：默认降级不崩溃，并给出原因", (not real_fan.ok) and bool(real_fan.reason) and bool(real_fan.note()),
      (real_fan.reason, real_fan.last_error))

# ---- Collector snapshot: fans fields and unavailable
class _StubPdh:
    def read_all(self):
        return {}


class _StubPawnio:
    temp = None
    kind = "amd"

    def sample(self):
        return None, None


class _StubGpu:
    def sample(self):
        return {"temp": 50.0, "power": None, "powerSource": None, "provider": "amd", "integrated": True,
                "name": "GPU", "load": 10.0, "load3d": None, "memUsedMB": 100.0, "memTotalMB": 512.0,
                "fanRpm": None, "fanPct": None, "clockMhz": 400.0, "memClockMhz": None, "clockSource": "AMD ADL PMLog"}


_sv_storage, _sv_disk_temp = sv.storage_devices, sv.read_disk_temperature
sv.storage_devices = lambda: []
sv.read_disk_temperature = lambda idx, bus=None: None
try:
    col = sv.DirectCollector.__new__(sv.DirectCollector)
    col.cpu = {"name": "x", "physical": 8, "logical": 16, "vendor": "amd", "baseMhz": None}
    col.pdh, col.pawnio, col.gpu = _StubPdh(), _StubPawnio(), _StubGpu()
    col.primary_luid, col._disks, col._disks_at, col._disk_temp, col._disk_temp_at = None, None, 0.0, None, 0.0
    col.fan = sv.CpuFanSensor(dev=FakeLpcDev("nct6793", (1080, 0x1FFF, 0x1FFF)))
    snap_f = col._build()
    check("快照 fans.cpu = 1250 / 来源 / 通道，且不再缺 fans.cpu",
          snap_f["fans"]["cpu"] == 1250.0 and snap_f["fans"]["cpuSource"] == "Super I/O · Nuvoton NCT6793D"
          and snap_f["fans"]["cpuChannel"] == 0 and "fans.cpu" not in snap_f["unavailable"]
          and "vrm.temp" not in snap_f["unavailable"], snap_f["fans"])
    col.fan = sv.CpuFanSensor(dev=FakeLpcDev("none"))
    snap_f2 = col._build()
    check("快照：无 Super I/O → fans.cpu None + cpuNote + unavailable 含 fans.cpu",
          snap_f2["fans"]["cpu"] is None and "Super I/O" in (snap_f2["fans"]["cpuNote"] or "")
          and "fans.cpu" in snap_f2["unavailable"], snap_f2["fans"])
finally:
    sv.storage_devices, sv.read_disk_temperature = _sv_storage, _sv_disk_temp

# ---- Inventory: CPU fan speed row
_PFAN = {"ok": True, "rpm": 1250.0, "chip": "Nuvoton NCT6793D", "channel": 0, "channelLabel": "通道 #1",
         "source": "Super I/O · Nuvoton NCT6793D", "reason": None, "error": None, "note": None}
info = {"pdh": _PDH, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"], "pawnio": _POK,
        "cpu": {}, "errors": {}, "fan": _PFAN}
snap = {"cpu": {"temp": 60.0}, "gpu": {"temp": 50.0, "clockMhz": 2610.0, "memClockMhz": 10501.0,
                                        "clockSource": "NVIDIA NVML"},
        "power": {"cpu": 80.0, "gpu": 120.0, "total": 200.0},
        "fans": {"cpu": 1250.0, "cpuSource": _PFAN["source"], "cpuChannel": 0, "cpuNote": None}}
inv = _inv(info, snap, memhw={"label": "DDR4-3200 · 2×16 GB"},
           ads=[{"name": "NVIDIA GeForce RTX 4070", "vendor": 0x10DE, "deviceId": 0x2786, "dedicatedMB": 12288.0}])
R = _rows(inv)
check("清单：CPU 风扇转速行 ok（来源 + 通道 + RPM）",
      R["CPU 风扇转速"]["s"] == "ok" and "Super I/O · Nuvoton NCT6793D" in R["CPU 风扇转速"]["v"]
      and "通道 #1" in R["CPU 风扇转速"]["v"] and "1250 RPM" in R["CPU 风扇转速"]["v"], R["CPU 风扇转速"])
info = {"pdh": _PDH, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"], "pawnio": _POK,
        "cpu": {}, "errors": {}, "fan": {"ok": False, "rpm": None, "source": None, "reason": "no_superio",
                                         "note": "未检测到主板 Super I/O 硬件监控（笔记本 / 迷你主机走 EC）"}}
inv = _inv(info, {"cpu": {"temp": 60.0}, "gpu": {"temp": 50.0, "clockMhz": 2610.0, "memClockMhz": 10501.0,
                                                  "clockSource": "NVIDIA NVML"},
                  "power": {"cpu": 80.0, "gpu": 120.0, "total": 200.0}, "fans": {"cpu": None}},
           memhw={"label": "DDR4-3200 · 2×16 GB"},
           ads=[{"name": "NVIDIA GeForce RTX 4070", "vendor": 0x10DE, "deviceId": 0x2786, "dedicatedMB": 12288.0}])
R = _rows(inv)
check("清单：无 Super I/O → na 且不计入待处理", R["CPU 风扇转速"]["s"] == "na"
      and "未检测到主板 Super I/O" in R["CPU 风扇转速"]["v"] and inv["issues"] == 0, (R["CPU 风扇转速"], inv["issues"]))

print("[13] 动态内存频率（AMD SMN 0x50200）")


class FakeSmnDev:
    def __init__(self, values):
        self.values = values
        self.reads = []

    def execute(self, name, inputs=(), out_count=0):
        if name == "ioctl_read_smn":
            addr = inputs[0]
            self.reads.append(("smn", addr))
            return [self.values.get(addr, 0)]
        if name == "ioctl_read_msr":
            addr = inputs[0]
            self.reads.append(("msr", addr))
            return [self.values.get(addr, 0)]
        raise AssertionError(name)


def _smn_cpu(values, bclk=100.0):
    c = sv.PawnIoCpu.__new__(sv.PawnIoCpu)
    c.ok = True
    c._dev = FakeSmnDev(values)
    c.bclk_mhz = bclk
    return c


# DDR4-3200 nominal 100 MHz BCLK → 16 × 100 = 1600
mc = _smn_cpu({0x50200: 48}).read_memory_clock()
check("DDR4-3200 标称 BCLK 100 MHz → 1600.0 MHz / 3200 MT/s",
      mc == {"mclkMhz": 1600.0, "dataRateMts": 3200, "bclkMhz": 100.0, "smn": "0x050200"}, mc)
# Measured spread-spectrum BCLK 99.5125 MHz → 16 × 99.5125 = 1592.2 (same order as CPU-Z)
mc = _smn_cpu({0x50200: 48}, bclk=99.5125).read_memory_clock()
check("展频 BCLK 99.5125 → 内存控制器 1592.2 MHz（CPU-Z 口径）",
      mc["mclkMhz"] == 1592.2 and mc["dataRateMts"] == 3184 and mc["bclkMhz"] == 99.51, mc)
mc = _smn_cpu({0x50200: 54}, bclk=99.5125).read_memory_clock()
check("DDR4-3600 展频 BCLK：18 × 99.5125 = 1791.2 / 3582", mc["mclkMhz"] == 1791.2
      and mc["dataRateMts"] == 3582, mc)
mc = _smn_cpu({0x50200: 0, 0x150200: 48}).read_memory_clock()
check("通道 0 读数为 0 时回退到通道 1（SMN 0x150200）", bool(mc) and mc["mclkMhz"] == 1600.0
      and mc["smn"] == "0x150200", mc)
mc = _smn_cpu({0x50200: 2400}).read_memory_clock(ddr5=True)
check("DDR5-4800：bits[15:0]=2400 → 倍率 24 → 2400.0 / 4800", bool(mc) and mc["mclkMhz"] == 2400.0
      and mc["dataRateMts"] == 4800, mc)
mc = _smn_cpu({0x50200: 0xFFFFFFFF}).read_memory_clock()
check("无效读数 → None（不伪造）", mc is None, mc)

# CPU current frequency: CurCpuFid[7:0] / CurCpuDfsId[13:8] × 2 × BCLK from MSR 0xC0010293
cf = _smn_cpu({0xC0010293: (45 | (2 << 8))}, bclk=99.5125).read_core_freq()
check("当前频率：FID 45 / DID 2（倍频 45×）× BCLK 99.5125 → 4478.1 MHz",
      bool(cf) and round(cf["mhz"], 1) == 4478.1 and cf["mult"] == 45.0, cf)
cf = _smn_cpu({0xC0010293: 0}).read_core_freq()
check("当前频率：MSR 为 0 → None（不伪造）", cf is None, cf)
cf = _smn_cpu({0xC0010293: 0xFF | (1 << 8)}).read_core_freq()
check("当前频率：明显越界读数 → None", cf is None, cf)


def _msr(vals):
    raw = 0
    for k, v in vals.items():
        raw |= (v & 0xFFFFFFFF) << (32 if k == "hi" else 0)
    return raw


raw_p0 = _msr({"hi": 0x80000000, "lo": 0}) | (64 | (4 << 8))      # PstateEn + FID 64 / DID 4 → P0 = 3200 MHz
check("P0 标称主频换算：FID 64 / DID 4 → 3200 MHz（200×64/4）",
      200.0 * (raw_p0 & 0xFF) / ((raw_p0 >> 8) & 0x3F) == 3200.0, hex(raw_p0))


class _StubPawnioMem(_StubPawnio):
    ok = True
    bclk_mhz = 99.5125

    def read_memory_clock(self, ddr5=False):
        return {"mclkMhz": 1592.2, "dataRateMts": 3184, "bclkMhz": 99.51, "smn": "0x050200"}

    def read_core_freq(self):
        return {"mhz": 4478.06, "mult": 45.0, "fid": 45, "did": 2}


_sv_storage, _sv_disk_temp = sv.storage_devices, sv.read_disk_temperature
sv.storage_devices = lambda: []
sv.read_disk_temperature = lambda idx, bus=None: None
try:
    col = sv.DirectCollector.__new__(sv.DirectCollector)
    col.cpu = {"name": "x", "physical": 8, "logical": 16, "vendor": "amd", "baseMhz": None}
    col.pdh, col.pawnio, col.gpu = _StubPdh(), _StubPawnioMem(), _StubGpu()
    col.primary_luid, col._disks, col._disks_at, col._disk_temp, col._disk_temp_at = None, None, 0.0, None, 0.0
    col.fan = sv.CpuFanSensor(dev=FakeLpcDev("nct6793", (1080, 0x1FFF, 0x1FFF)))
    snap_m = col._build()
    mm = snap_m["memory"]
    check("快照 memory 带动态时钟字段（clockMhz / dataRateMts / bclkMhz / clockSource）",
          mm.get("clockMhz") == 1592.2 and mm.get("dataRateMts") == 3184
          and mm.get("bclkMhz") == 99.51
          and mm.get("clockSource") == "AMD SMN 0x050200",
          {k: mm.get(k) for k in ("clockMhz", "dataRateMts", "bclkMhz", "clockSource")})
    cm = snap_m["cpu"]
    check("快照 cpu 带当前频率 / 倍频 / BCLK / 来源",
          cm.get("freqMhz") == 4478 and cm.get("multiplier") == 45.0 and cm.get("bclkMhz") == 99.51
          and cm.get("freqSource") == "AMD MSR 0xC0010293",
          {k: cm.get(k) for k in ("freqMhz", "multiplier", "bclkMhz", "freqSource")})
finally:
    sv.storage_devices, sv.read_disk_temperature = _sv_storage, _sv_disk_temp

inv = _inv({"pdh": _PDH, "gpu": _GPUNV, "adl": _GPUNV["adl"], "nvml": _GPUNV["nvml"], "pawnio": _POK,
            "cpu": {}, "errors": {}, "fan": _PFAN},
           {"memory": {"clockMhz": 1592.2, "dataRateMts": 3184, "bclkMhz": 99.512,
                       "clockSource": "AMD SMN 0x050200"},
            "cpu": {"temp": 60.0, "freqMhz": 4478, "multiplier": 45.0, "bclkMhz": 99.51,
                    "freqSource": "AMD MSR 0xC0010293"},
            "gpu": {"temp": 50.0}, "power": {"cpu": 80.0, "gpu": 120.0, "total": 200.0},
            "fans": {"cpu": 1250.0}},
           memhw={"label": "DDR4-3200 · 2×16 GB"}, ads=[])
R = _rows(inv)
check("清单：内存频率行动态值 ok（一位小数 MCLK + 实际 MT/s，不显示 BCLK）", R["内存频率"]["s"] == "ok"
      and "1592.2 MHz" in R["内存频率"]["v"] and "3184 MT/s" in R["内存频率"]["v"]
      and "BCLK" not in R["内存频率"]["v"], R["内存频率"])
check("清单：CPU 当前频率行 ok（仅当前频率，不显示倍频/BCLK）", R["CPU 当前频率"]["s"] == "ok"
      and "4478 MHz" in R["CPU 当前频率"]["v"]
      and "倍频" not in R["CPU 当前频率"]["v"] and "BCLK" not in R["CPU 当前频率"]["v"], R["CPU 当前频率"])

def check_language_preferences():
    with tempfile.TemporaryDirectory() as config, patch.object(sv, "config_dir", return_value=config):
        with patch.object(ui_i18n, "windows_display_language", return_value="zh-Hant"):
            check("首次桌面启动保存 Windows 显示语言", load_desktop_lang(sv) == "zh-Hant"
                  and sv.load_config() == {"desktopDefaultLang": "zh-Hant"})
        with patch.object(ui_i18n, "windows_display_language", return_value="en"):
            check("Windows 语言变更后保留首次默认语言", load_desktop_lang(sv) == "zh-Hant")

        with sv.ExclusiveHTTPServer(("127.0.0.1", 0), sv.Handler) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            port = httpd.server_address[1]
            origin = f"http://127.0.0.1:{port}"

            def request(method="GET", lang=None, **headers):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    body = None if lang is None else json.dumps({"lang": lang})
                    if method == "POST":
                        headers["Content-Type"] = "application/json"
                    connection.request(method, "/api/language", body, headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            try:
                check("桌面自动默认值不覆盖本机网页", request() == (200, {"lang": None}))
                sv.save_config({"port": 188})
                check("本机网页选择写入桌面配置",
                      request("POST", "en", Origin=origin) == (200, {"lang": "en"})
                      and load_desktop_lang(sv) == "en" and sv.load_config().get("port") == 188)
                sv.save_config({"lang": "zh-CN"})
                check("桌面选择可供本机网页读取", request() == (200, {"lang": "zh-CN"}))
                check("仅接受本机同源页面提交有效语言",
                      request("POST", "en", Origin=origin, Host=f"localhost:{port}")[0] == 403
                      and request("POST", "en")[0] == 403
                      and request("POST", "fr", Origin=origin)[0] == 400
                      and sv.shared_language() == "zh-CN")
            finally:
                httpd.shutdown()
                thread.join()


check_language_preferences()
print("\n结果：%s" % ("全部通过" if not fails else "失败 %s" % fails))
sys.exit(1 if fails else 0)
