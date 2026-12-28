#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Probe whether the AMD iGPU (Cezanne / Radeon Graphics) exposes a direct power channel:
1) ADL2_New_QueryPMLogData_Get full sensor dump
2) Availability of OverdriveN / Overdrive8 interfaces
Read-only probe; changes nothing.
"""
import ctypes
import struct
import sys

ADL_MAX_PMLOG_SENSORS = 256
ADAPTER_INFO_SIZE = 2080
MALLOC_CB = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_int)

keep = []


def malloc_cb(size):
    b = ctypes.create_string_buffer(size + 16)
    keep.append(b)
    return ctypes.addressof(b)


class Sensor(ctypes.Structure):
    _fields_ = [("supported", ctypes.c_int), ("value", ctypes.c_int)]


class PmlogData(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("sensors", Sensor * ADL_MAX_PMLOG_SENSORS)]


def main():
    dll = ctypes.CDLL("atiadlxx.dll")
    ctx = ctypes.c_void_p()
    cb = MALLOC_CB(malloc_cb)
    dll.ADL2_Main_Control_Create.argtypes = [MALLOC_CB, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    rc = dll.ADL2_Main_Control_Create(cb, 1, ctypes.byref(ctx))
    print("Main_Control_Create rc=%d" % rc)
    if rc != 0:
        return

    num = ctypes.c_int(0)
    dll.ADL2_Adapter_NumberOfAdapters_Get.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    rc = dll.ADL2_Adapter_NumberOfAdapters_Get(ctx, ctypes.byref(num))
    print("NumberOfAdapters rc=%d n=%d" % (rc, num.value))

    n = min(num.value, 16)
    buf = ctypes.create_string_buffer(ADAPTER_INFO_SIZE * n)
    ctypes.c_int.from_buffer(buf, 0).value = ADAPTER_INFO_SIZE
    dll.ADL2_Adapter_AdapterInfo_Get.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    rc = dll.ADL2_Adapter_AdapterInfo_Get(ctx, buf, ADAPTER_INFO_SIZE * n)
    print("AdapterInfo_Get rc=%d" % rc)
    adapters = []
    for i in range(n):
        b = bytes(buf[i * ADAPTER_INFO_SIZE:(i + 1) * ADAPTER_INFO_SIZE])
        vendor = struct.unpack_from("<i", b, 276)[0]
        name = b[280:536].split(b"\0", 1)[0].decode("latin-1", "replace").strip()
        bus = struct.unpack_from("<i", b, 544)[0] if len(b) >= 548 else -1
        adapters.append((i, vendor, name, bus))
        print("  adapter[%d] vendor=0x%04X name=%r" % (i, vendor & 0xFFFF, name))

    # Check exported functions
    for fn in ("ADL2_New_QueryPMLogData_Get", "ADL2_OverdriveN_Power_Get",
               "ADL2_OverdriveN_Temperature_Get", "ADL2_Overdrive8_Init_Setting_Get",
               "ADL2_Overdrive8_Current_Setting_Get", "ADL2_Adapter_PMLog_Support_Get",
               "ADL2_Adapter_VRAMUsage_Get", "ADL2_Adapter_MemoryInfo_Get"):
        try:
            getattr(dll, fn)
            print("export %-40s YES" % fn)
        except AttributeError:
            print("export %-40s NO" % fn)

    query = getattr(dll, "ADL2_New_QueryPMLogData_Get", None)
    if query is None:
        print("ADL2_New_QueryPMLogData_Get 不存在，无法读取 PMLog")
        return
    query.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(PmlogData)]
    query.restype = ctypes.c_int

    for idx, vendor, name, bus in adapters:
        data = PmlogData()
        data.size = ctypes.sizeof(PmlogData)
        rc = query(ctx, idx, ctypes.byref(data))
        print("\n--- adapter %d %r : QueryPMLogData rc=%d size=%d" % (idx, name, rc, ctypes.sizeof(PmlogData)))
        if rc != 0:
            continue
        cnt = 0
        for sid in range(ADL_MAX_PMLOG_SENSORS):
            s = data.sensors[sid]
            if s.supported:
                cnt += 1
                print("  sensor[%3d] supported=%d value=%d" % (sid, s.supported, s.value))
        print("  supported sensors: %d" % cnt)


if __name__ == "__main__":
    main()
