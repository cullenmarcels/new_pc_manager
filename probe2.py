#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Second hardware probe (run elevated).

A. CPU temperature under load (validates the -49 C offset logic) + package power
B. SuperIO discovery through the LpcIO module (correct call order: select_slot -> enter config -> find_bars)
C. ACPI EC ports 0x62/0x66 protocol test (LpcACPIEC module)
D. Storage temperature with a corrected STORAGE_PROPERTY_QUERY (12 bytes)

Writes probe2_report.txt next to this file.
"""
import ctypes
import ctypes.wintypes as wt
import os
import struct
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
MODS = os.path.join(BASE, "vendor", "pawnio", "modules")
LINES = []


def log(*parts):
    s = " ".join(str(p) for p in parts)
    LINES.append(s)
    print(s)


# --------------------------------------------------------------------------- A
def cpu_temp(dev):
    raw = dev.execute("ioctl_read_smn", [0x00059800], 1)[0] & 0xFFFFFFFF
    rawc = ((raw >> 21) & 0x7FF) * 0.125
    flag = (raw & 0x80000) != 0 or (raw & 0x30000) == 0x30000
    return rawc - 49.0 if flag else rawc, raw, flag


def pkg_energy(dev):
    return dev.execute("ioctl_read_msr", [0xC001029B], 1)[0] & 0xFFFFFFFF


def probe_cpu_load():
    log("== A. CPU temperature under load ==")
    from pawnio_client import PawnIO
    dev = PawnIO(os.path.join(MODS, "AMDFamily17.bin"))
    try:
        unit = dev.execute("ioctl_read_msr", [0xC0010299], 1)[0]
        esu = (unit >> 8) & 0x1F
        log("MSR_PWR_UNIT esu=%d" % esu)

        idle = []
        for _ in range(4):
            t, raw, flag = cpu_temp(dev)
            idle.append(round(t, 2))
            time.sleep(1.0)
        log("idle temps (4s):", idle, "| last raw=%#010x flag=%s" % (raw, flag))

        stop = threading.Event()

        def burn():
            x = 0
            while not stop.is_set():
                x = (x * 1103515245 + 12345) & 0x7FFFFFFF
                x ^= (x >> 7)
            return x

        threads = [threading.Thread(target=burn, daemon=True) for _ in range(os.cpu_count() or 8)]
        e0 = pkg_energy(dev); t0 = time.monotonic()
        for th in threads:
            th.start()
        stress = []
        for _ in range(8):
            time.sleep(1.0)
            stress.append(round(cpu_temp(dev)[0], 2))
        e1 = pkg_energy(dev); t1 = time.monotonic()
        stop.set()
        for th in threads:
            th.join(timeout=2)
        de = (e1 - e0) if e1 >= e0 else (0x100000000 - e0 + e1)
        log("stress temps (8s, %d threads):" % len(threads), stress)
        log("pkg power under stress: %.2f W (delta=%d, %.2fs)" % (de * (2.0 ** -esu) / (t1 - t0), de, t1 - t0))

        after = []
        for _ in range(5):
            time.sleep(1.0)
            after.append(round(cpu_temp(dev)[0], 2))
        log("after load (5s):", after)

        # SVI planes, decoded the LHM way
        tfn = dev.execute("ioctl_read_smn", [0x0005A008], 1)[0] & 0xFFFFFFFF
        log("SVI0_TFN raw=%#010x (bit0=core active, bit1=soc active)" % tfn)
        for off in (0xC, 0x10):
            v = dev.execute("ioctl_read_smn", [0x0005A000 + off], 1)[0] & 0xFFFFFFFF
            code = (v >> 16) & 0xFF
            log("  SVI +%#x raw=%#010x code=%d -> vdd=%.4f V" % (off, v, code, 1.55 - 0.00625 * code))
    finally:
        dev.close()


# --------------------------------------------------------------------------- B
def superio_inb(dev, reg):
    return dev.execute("ioctl_superio_inb", [reg], 1)[0] & 0xFF


def superio_inw(dev, reg):
    return dev.execute("ioctl_superio_inw", [reg], 1)[0] & 0xFFFF


def superio_outb(dev, reg, val):
    dev.execute("ioctl_superio_outb", [reg, val], 0)


def pio_outb(dev, port, val):
    dev.execute("ioctl_pio_outb", [port, val], 0)


def pio_inb(dev, port):
    return dev.execute("ioctl_pio_inb", [port], 1)[0] & 0xFF


def probe_superio():
    log("\n== B. SuperIO discovery (LpcIO module) ==")
    from pawnio_client import PawnIO, PawnIOError
    for slot, base in ((0, 0x2E), (1, 0x4E)):
        dev = PawnIO(os.path.join(MODS, "LpcIO.bin"))
        try:
            dev.execute("ioctl_select_slot", [slot], 0)
            found = None
            # --- ITE legacy sequence
            try:
                for v in (0x87, 0x01, 0x55, 0x55 if base == 0x2E else 0xAA):
                    pio_outb(dev, base, v)
                cid = superio_inw(dev, 0x20)
                if cid not in (0x0000, 0xFFFF):
                    found = ("ITE", cid)
                pio_outb(dev, base, 0x02); pio_outb(dev, base + 1, 0x02)
            except PawnIOError as e:
                log("  slot %d ITE seq err: %s" % (slot, e))
            # --- Winbond / Nuvoton / Fintek sequence
            if not found:
                try:
                    pio_outb(dev, base, 0x87); pio_outb(dev, base, 0x87)
                    cid = superio_inw(dev, 0x20)
                    if cid not in (0x0000, 0xFFFF):
                        found = ("WBNT", cid)
                    else:
                        pio_outb(dev, base, 0xAA)
                except PawnIOError as e:
                    log("  slot %d WBNT seq err: %s" % (slot, e))
            # --- SMSC sequence
            if not found:
                try:
                    pio_outb(dev, base, 0x55)
                    cid = superio_inw(dev, 0x20)
                    if cid not in (0x0000, 0xFFFF):
                        found = ("SMSC", cid)
                    else:
                        pio_outb(dev, base, 0xAA)
                except PawnIOError as e:
                    log("  slot %d SMSC seq err: %s" % (slot, e))
            log("slot %d (port %#04x): %s" % (slot, base, ("%s chipId=%#06x" % found) if found else "no chip"))
            if not found:
                continue
            family, cid = found

            # re-enter config mode for the winning family, then find bars
            if family == "ITE":
                for v in (0x87, 0x01, 0x55, 0x55 if base == 0x2E else 0xAA):
                    pio_outb(dev, base, v)
            elif family == "WBNT":
                pio_outb(dev, base, 0x87); pio_outb(dev, base, 0x87)
            else:
                pio_outb(dev, base, 0x55)
            try:
                dev.execute("ioctl_find_bars", [], 0)
                log("  find_bars: OK")
            except PawnIOError as e:
                log("  find_bars: %s" % e)

            # scan logical devices
            for ldn in range(0x20):
                try:
                    superio_outb(dev, 0x07, ldn)
                    sel = superio_inb(dev, 0x07)
                    if sel != ldn:
                        continue
                    bar0 = superio_inw(dev, 0x60)
                    bar1 = superio_inw(dev, 0x62)
                    en = superio_inb(dev, 0x30)
                    if (bar0 or bar1) and bar0 not in (0xFFFF,):
                        log("  ldn %#04x enabled=%#x bar0=%#06x bar1=%#06x" % (ldn, en, bar0, bar1))
                        b = bar0 & 0xFFF8
                        if b >= 0x100:
                            try:
                                vals = " ".join("%02x" % pio_inb(dev, b + i) for i in range(8))
                                log("       pio@%#06x = %s" % (b, vals))
                            except PawnIOError as e:
                                log("       pio@%#06x read err: %s" % (b, e))
                except PawnIOError as e:
                    log("  ldn %#04x err: %s" % (ldn, e))
                    break

            # exit config mode
            try:
                if family == "ITE":
                    if base == 0x2E:
                        pio_outb(dev, base, 0x02); pio_outb(dev, base + 1, 0x02)
                else:
                    pio_outb(dev, base, 0xAA)
            except PawnIOError:
                pass
        finally:
            dev.close()


# --------------------------------------------------------------------------- C
def probe_ec():
    log("\n== C. ACPI EC ports (LpcACPIEC module) ==")
    from pawnio_client import PawnIO, PawnIOError
    dev = PawnIO(os.path.join(MODS, "LpcACPIEC.bin"))
    try:
        def rd(port):
            return dev.execute("ioctl_pio_read", [port], 1)[0] & 0xFF

        def wr(port, val):
            dev.execute("ioctl_pio_write", [port, val], 0)

        st = rd(0x66)
        log("status port 0x66 = %#04x (bit1=IBF, bit0=OBF)" % st)
        if st == 0xFF:
            log("-> nothing responding at ACPI EC ports")
            return
        # wait IBF clear
        for _ in range(2000):
            if (rd(0x66) & 0x02) == 0:
                break
            time.sleep(0.001)
        wr(0x66, 0x80)  # read EC RAM
        time.sleep(0.002)
        for _ in range(2000):
            if (rd(0x66) & 0x02) == 0:
                break
            time.sleep(0.001)
        wr(0x62, 0x00)
        got = []
        for off in range(0x00, 0x40):
            for _ in range(2000):
                if (rd(0x66) & 0x02) == 0:
                    break
                time.sleep(0.001)
            wr(0x66, 0x80)
            time.sleep(0.001)
            wr(0x62, off)
            time.sleep(0.002)
            for _ in range(2000):
                if (rd(0x66) & 0x01) == 1:
                    break
                time.sleep(0.001)
            got.append(rd(0x62))
        log("EC RAM 0x00-0x3F:", " ".join("%02x" % v for v in got))
    except PawnIOError as e:
        log("EC err:", e)
    finally:
        dev.close()


# --------------------------------------------------------------------------- D
def probe_storage():
    log("\n== D. Storage temperature (corrected query) ==")
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wt.HANDLE
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                    ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.DeviceIoControl.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]
    IOCTL = 0x2D1400
    for i in range(8):
        path = r"\\.\PhysicalDrive%d" % i
        h = k32.CreateFileW(path, 0, 0x1 | 0x2, None, 3, 0, None)
        if not h or h == ctypes.c_void_p(-1).value:
            continue
        try:
            query = struct.pack("<III", 19, 0, 0)  # STORAGE_PROPERTY_QUERY (12 bytes)
            qbuf = ctypes.create_string_buffer(query, len(query))
            out = ctypes.create_string_buffer(1024)
            written = wt.DWORD(0)
            ok = k32.DeviceIoControl(h, IOCTL, qbuf, len(query), out, 1024, ctypes.byref(written), None)
            if not ok:
                log("  %s: FAIL err=%d" % (path, ctypes.get_last_error()))
                continue
            raw = bytes(out[:written.value or 0])
            log("  %s: %d bytes: %s" % (path, len(raw), raw[:48].hex()))
        finally:
            k32.CloseHandle(h)


if __name__ == "__main__":
    for fn in (probe_cpu_load, probe_superio, probe_ec):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log("!! %s failed: %r" % (fn.__name__, e))
    probe_storage()
    out = os.path.join(BASE, "probe2_report.txt")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(LINES) + "\n")
    print("\nreport written:", out)
