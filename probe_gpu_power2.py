#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""In-depth GPU power channel probe:
1) ADL2_Adapter_PMLog_Support_Get official support bitmap
2) Continuously sample PMLog sensors to observe stability and magnitude of GFX_POWER / ASIC_POWER / CPU_POWER
3) Cross-check against /api/sensors (PawnIO CPU package power, GPU temperature, GPU load)
"""
import ctypes
import json
import struct
import time
import urllib.request

ADL_MAX_PMLOG_SENSORS = 256
ADAPTER_INFO_SIZE = 2080
MALLOC_CB = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_int)
keep = []

NAMES = {
    1: "GFXCLK(MHz)", 2: "MEMCLK(MHz)", 3: "SOCCLK(MHz)", 7: "VCNCLK(MHz)",
    8: "TEMP_EDGE(C)", 14: "FAN_RPM", 15: "FAN_PCT",
    16: "SOC_VOLT(mV)", 17: "SOC_POWER", 18: "SOC_CURRENT",
    19: "ACTIVITY_GFX", 20: "ACTIVITY_MEM",
    21: "GFX_VOLT(mV)", 22: "MEM_VOLT(mV)", 23: "ASIC_POWER",
    28: "TEMP_GFX(C)", 29: "TEMP_SOC(C)", 30: "GFX_POWER", 31: "GFX_CURRENT",
    32: "TEMP_CPU(C)", 33: "CPU_POWER", 34: "CPUCLK(MHz)", 35: "THROTTLER",
    38: "SMART_PWR_CPU", 39: "SMART_PWR_DGPU", 40: "BUS_SPEED", 41: "BUS_LANES",
}


def malloc_cb(size):
    b = ctypes.create_string_buffer(size + 16)
    keep.append(b)
    return ctypes.addressof(b)


class Sensor(ctypes.Structure):
    _fields_ = [("supported", ctypes.c_int), ("value", ctypes.c_int)]


class PmlogData(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("sensors", Sensor * ADL_MAX_PMLOG_SENSORS)]


class PmlogSupport(ctypes.Structure):
    _fields_ = [("sensors", ctypes.c_ushort * ADL_MAX_PMLOG_SENSORS),
                ("reserved", ctypes.c_int * 16)]


def api_sensors():
    try:
        with urllib.request.urlopen("http://127.0.0.1:188/api/sensors", timeout=2) as r:
            return json.load(r)
    except Exception as e:  # noqa: BLE001
        return {"err": str(e)}


def main():
    dll = ctypes.CDLL("atiadlxx.dll")
    ctx = ctypes.c_void_p()
    cb = MALLOC_CB(malloc_cb)
    dll.ADL2_Main_Control_Create.argtypes = [MALLOC_CB, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    assert dll.ADL2_Main_Control_Create(cb, 1, ctypes.byref(ctx)) == 0

    sup = getattr(dll, "ADL2_Adapter_PMLog_Support_Get")
    sup.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(PmlogSupport)]
    for idx in (0, 1):
        info = PmlogSupport()
        rc = sup(ctx, idx, ctypes.byref(info))
        bits = [i for i in range(ADL_MAX_PMLOG_SENSORS) if info.sensors[i]]
        print("PMLog_Support_Get adapter=%d rc=%d supported_ids=%s" % (idx, rc, bits))
        if idx == 0 and rc == 0:
            print("  ->", ", ".join("%d:%s" % (i, NAMES.get(i, "?")) for i in bits))

    query = getattr(dll, "ADL2_New_QueryPMLogData_Get")
    query.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(PmlogData)]
    query.restype = ctypes.c_int

    # OverdriveN temperature reference
    odt = getattr(dll, "ADL2_OverdriveN_Temperature_Get")
    odt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]

    print("\n连续采样 adapter 0（每 0.5s，共 12s）：")
    hdr = "t   gfxclk temp_edge temp_gfx temp_cpu  asicW  gfxW gfxA cpuW cpuclk act_gfx | odTemp | cpuPkgW gpuLoad gpuTemp"
    print(hdr)
    t0 = time.time()
    for _ in range(24):
        d = PmlogData()
        d.size = ctypes.sizeof(PmlogData)
        rc = query(ctx, 0, ctypes.byref(d))
        v = {i: d.sensors[i].value for i in range(ADL_MAX_PMLOG_SENSORS)}
        t = ctypes.c_int(0)
        rc2 = odt(ctx, 0, 0, ctypes.byref(t))
        s = api_sensors()
        cpu_pw = (s.get("power") or {}).get("cpu")
        gpu = s.get("gpu") or {}
        print("%4.1f %6d %8d %8d %8d %6d %5d %4d %4d %6d %7d | %6s | %7s %7s %7s" % (
            time.time() - t0, v.get(1, -1), v.get(8, -1), v.get(28, -1), v.get(32, -1),
            v.get(23, -1), v.get(30, -1), v.get(31, -1), v.get(33, -1), v.get(34, -1),
            v.get(19, -1), (t.value / 1000.0 if rc2 == 0 else None),
            cpu_pw, gpu.get("load"), gpu.get("temp")))
        time.sleep(0.5)


if __name__ == "__main__":
    main()
