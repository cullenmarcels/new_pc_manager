#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Under GPU load, compare ADL PMLog GFX_POWER / ASIC_POWER / SOC_POWER against Windows GPU load and CPU package power."""
import ctypes
import json
import os
import subprocess
import tempfile
import time
import urllib.request

ADL_MAX_PMLOG_SENSORS = 256
MALLOC_CB = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_int)
keep = []
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
HERE = os.path.dirname(os.path.abspath(__file__))


def malloc_cb(size):
    b = ctypes.create_string_buffer(size + 16)
    keep.append(b)
    return ctypes.addressof(b)


class Sensor(ctypes.Structure):
    _fields_ = [("supported", ctypes.c_int), ("value", ctypes.c_int)]


class PmlogData(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("sensors", Sensor * ADL_MAX_PMLOG_SENSORS)]


def api():
    try:
        with urllib.request.urlopen("http://127.0.0.1:188/api/sensors", timeout=2) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001
        return {}


def main():
    dll = ctypes.CDLL("atiadlxx.dll")
    ctx = ctypes.c_void_p()
    cb = MALLOC_CB(malloc_cb)
    dll.ADL2_Main_Control_Create.argtypes = [MALLOC_CB, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    assert dll.ADL2_Main_Control_Create(cb, 1, ctypes.byref(ctx)) == 0
    query = getattr(dll, "ADL2_New_QueryPMLogData_Get")
    query.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(PmlogData)]
    query.restype = ctypes.c_int

    prof = tempfile.mkdtemp(prefix="edge-gpuload-")
    url = "file:///" + os.path.join(HERE, "gpu_load.html").replace("\\", "/")
    args = [EDGE, "--headless=new", "--enable-gpu", "--ignore-gpu-blocklist", "--use-angle=d3d11",
            "--disable-gpu-sandbox", "--no-first-run", "--disable-extensions",
            "--user-data-dir=" + prof, url]
    print("launch:", " ".join(args[:6]), "...")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(3)
        print("t    gpuLoad  gpuTemp | gfxclk gfxW gfxA asicW socW socA cpuW | cpuPkgW cpuTemp")
        for i in range(20):
            d = PmlogData()
            d.size = ctypes.sizeof(PmlogData)
            rc = query(ctx, 0, ctypes.byref(d))
            v = {k: d.sensors[k].value for k in range(ADL_MAX_PMLOG_SENSORS)}
            s = api()
            gpu = s.get("gpu") or {}
            print("%4.1f %7s %7s | %6d %4d %4d %5d %4d %4d %4d | %7s %7s" % (
                i * 0.5, gpu.get("load"), gpu.get("temp"),
                v.get(1, -1), v.get(30, -1), v.get(31, -1), v.get(23, -1),
                v.get(17, -1), v.get(18, -1), v.get(33, -1),
                (s.get("power") or {}).get("cpu"), (s.get("cpu") or {}).get("temp")))
            time.sleep(0.5)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()
        print("edge exit:", proc.poll())


if __name__ == "__main__":
    main()
