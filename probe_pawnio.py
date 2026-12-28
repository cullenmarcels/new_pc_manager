#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-off hardware probe for the direct-read collector (run elevated).

Tests, in order:
  1. PawnIO device open (admin only)
  2. AMD family 17h CPU: SMN temperature 0x59800, RAPL package power MSRs, SVI voltage
  3. SuperIO scan through LpcIO module (ITE / Winbond-Nuvoton / SMSC entry sequences)
  4. Storage temperature via IOCTL_STORAGE_QUERY_PROPERTY(StorageDeviceTemperatureProperty)
  5. ACPI EC status ports (read-only)

Writes a plain-text report next to this file: probe_report.txt
"""
import ctypes
import ctypes.wintypes as wt
import os
import struct
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
MODS = os.path.join(BASE, "vendor", "pawnio", "modules")

LINES = []


def log(*parts):
    s = " ".join(str(p) for p in parts)
    LINES.append(s)
    print(s)


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def probe_pawnio():
    log("== 1. PawnIO ==")
    log("admin:", is_admin())
    try:
        from pawnio_client import PawnIO, PawnIOError
    except Exception as e:  # noqa: BLE001
        log("import pawnio_client failed:", e)
        return False
    try:
        dev = PawnIO()
        log("device open: OK")
        dev.close()
        return True
    except PawnIOError as e:
        log("device open: FAIL", e)
        return False


def probe_cpu():
    log("\n== 2. CPU (AMD family 17h module) ==")
    from pawnio_client import PawnIO, PawnIOError
    path = os.path.join(MODS, "AMDFamily17.bin")
    try:
        dev = PawnIO(path)
    except PawnIOError as e:
        log("load AMDFamily17.bin failed:", e)
        return
    try:
        # --- temperature: F17H_M01H_THM_TCON_CUR_TMP (0x00059800)
        raw = dev.execute("ioctl_read_smn", [0x00059800], 1)[0] & 0xFFFFFFFF
        raw_temp = ((raw >> 21) * 125) / 1000.0
        offset_flag = bool((raw & 0x80000) or (raw & 0x30000) == 0x30000)
        t = raw_temp - 49.0 if offset_flag else raw_temp
        log("SMN 0x59800 raw=%#010x -> temp=%.2f C (offsetFlag=%s rawCalc=%.2f)" % (raw, t, offset_flag, raw_temp))

        # --- CCD temps (Zen3 uses 0x59954 + 4*i)
        ccds = []
        for i in range(4):
            try:
                v = dev.execute("ioctl_read_smn", [0x00059954 + i * 4], 1)[0] & 0xFFFFFFFF
            except PawnIOError:
                break
            val = v & 0xFFF
            if val > 0:
                ccds.append(round((val * 125 - 305000) / 1000.0, 2))
        log("CCD temps:", ccds or "(none)")

        # --- SVI planes (0x5A000 + offsets); Zen3 Vermeer uses 0x10/0x0C, others 0x0C/0x10
        for off in (0x8, 0xC, 0x10, 0x14):
            try:
                v = dev.execute("ioctl_read_smn", [0x0005A000 + off], 1)[0] & 0xFFFFFFFF
            except PawnIOError as e:
                log("  SVI +%#x: ERR %s" % (off, e))
                continue
            vdd = (v >> 16) & 0xFF
            log("  SVI +%#x raw=%#010x vddCode=%d -> %.4f V" % (off, v, vdd, 1.550 - 0.00625 * vdd))

        # --- package power: MSR 0xC0010299 (unit) + 0xC001029B (package energy)
        try:
            unit = dev.execute("ioctl_read_msr", [0xC0010299], 1)[0]
            esu = (unit >> 8) & 0x1F
            log("MSR 0xC0010299=%#x esu=%d" % (unit & 0xFFFFFFFFFFFFFFFF, esu))
        except PawnIOError as e:
            log("read MSR_PWR_UNIT failed:", e)
            esu = None
        if esu is not None:
            e1 = dev.execute("ioctl_read_msr", [0xC001029B], 1)[0] & 0xFFFFFFFF
            t1 = time.monotonic()
            time.sleep(1.5)
            e2 = dev.execute("ioctl_read_msr", [0xC001029B], 1)[0] & 0xFFFFFFFF
            t2 = time.monotonic()
            if e2 >= e1:
                de = e2 - e1
            else:
                de = (0x100000000 - e1) + e2
            dt = t2 - t1
            watts = de * (2.0 ** -esu) / dt
            log("pkg energy delta=%d over %.2fs -> %.2f W (raw e1=%d e2=%d)" % (de, dt, watts, e1, e2))
    except Exception as e:  # noqa: BLE001
        log("cpu probe error:", repr(e))
    finally:
        dev.close()


def probe_superio():
    log("\n== 3. SuperIO scan (LpcIO module) ==")
    from pawnio_client import PawnIO, PawnIOError
    try:
        dev = PawnIO(os.path.join(MODS, "LpcIO.bin"))
    except PawnIOError as e:
        log("load LpcIO.bin failed:", e)
        return

    def inb(port):
        return dev.execute("ioctl_pio_inb", [port], 1)[0] & 0xFF

    def outb(port, val):
        dev.execute("ioctl_pio_outb", [port, val], 0)

    try:
        for base in (0x2E, 0x4E):
            found = []
            # ITE legacy entry
            try:
                outb(base, 0x87); outb(base, 0x01); outb(base, 0x55); outb(base, 0x55 if base == 0x2E else 0xAA)
                hi, lo = inb(base + 1), None
                # read reg 0x20 then 0x21
                outb(base, 0x20); a = inb(base + 1)
                outb(base, 0x21); b = inb(base + 1)
                cid = (a << 8) | b
                if cid not in (0x0000, 0xFFFF):
                    found.append(("ITE", cid))
                # exit
                outb(base, 0x02); outb(base + 1, 0x02)
            except PawnIOError as e:
                log("  ITE entry on %#x err:" % base, e)
            # Winbond / Nuvoton / Fintek entry
            try:
                outb(base, 0x87); outb(base, 0x87)
                outb(base, 0x20); a = inb(base + 1)
                outb(base, 0x21); b = inb(base + 1)
                cid = (a << 8) | b
                if cid not in (0x0000, 0xFFFF):
                    found.append(("WBNT", cid))
                outb(base, 0xAA)
            except PawnIOError as e:
                log("  WBNT entry on %#x err:" % base, e)
            # SMSC entry
            try:
                outb(base, 0x55)
                outb(base, 0x20); a = inb(base + 1)
                outb(base, 0x21); b = inb(base + 1)
                cid = (a << 8) | b
                if cid not in (0x0000, 0xFFFF):
                    found.append(("SMSC", cid))
                outb(base, 0xAA)
            except PawnIOError as e:
                log("  SMSC entry on %#x err:" % base, e)
            seen = set()
            uniq = []
            for v in found:
                if v not in seen:
                    seen.add(v); uniq.append(v)
            log("  port %#x: %s" % (base, ", ".join("%s chipId=%#06x" % v for v in uniq) if uniq else "no chip"))
    finally:
        dev.close()


def probe_storage():
    log("\n== 4. Storage temperature (IOCTL_STORAGE_QUERY_PROPERTY) ==")
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wt.HANDLE
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                    ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.DeviceIoControl.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]
    IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
    StorageDeviceTemperatureProperty = 19
    for i in range(12):
        path = r"\\.\PhysicalDrive%d" % i
        h = k32.CreateFileW(path, 0, 0x1 | 0x2, None, 3, 0, None)
        if not h or h == ctypes.c_void_p(-1).value:
            continue
        try:
            query = struct.pack("<II", StorageDeviceTemperatureProperty, 0)
            qbuf = ctypes.create_string_buffer(query, len(query))
            out = ctypes.create_string_buffer(2048)
            written = wt.DWORD(0)
            ok = k32.DeviceIoControl(h, IOCTL_STORAGE_QUERY_PROPERTY, qbuf, len(query), out, 2048,
                                     ctypes.byref(written), None)
            if not ok:
                err = ctypes.get_last_error()
                log("  %s: FAIL err=%d" % (path, err))
                continue
            raw = bytes(out[:written.value or 0])
            if len(raw) < 16:
                log("  %s: short desc %d bytes" % (path, len(raw)))
                continue
            version, size, crit, warn, info_count = struct.unpack_from("<IIHHH", raw, 0)
            temps = []
            off = 20  # 4+4+2+2+2+2 pad + 8 reserved
            for j in range(min(info_count, 8)):
                idx, temp = struct.unpack_from("<Hh", raw, off)
                temps.append((idx, temp))
                off += 12  # STORAGE_TEMPERATURE_INFO: WORD Index; SHORT Temp; SHORT over; WORD under; 4 bytes flags; 4 reserved -> 16? see note
            log("  %s: version=%#x size=%d critical=%d warning=%d sensors=%d temps=%s" % (
                path, version, size, crit, warn, info_count, temps))
        except Exception as e:  # noqa: BLE001
            log("  %s: ERR %r" % (path, e))
        finally:
            k32.CloseHandle(h)


def probe_ec_ports():
    log("\n== 5. ACPI EC ports (read-only) ==")
    from pawnio_client import PawnIO, PawnIOError
    try:
        dev = PawnIO(os.path.join(MODS, "LpcACPIEC.bin"))
    except PawnIOError as e:
        log("load LpcACPIEC.bin failed:", e)
        return
    try:
        for p in (0x62, 0x66, 0x68, 0x6C):
            v = dev.execute("ioctl_pio_read", [p], 1)[0] & 0xFF
            log("  port %#04x read %#04x" % (p, v))
    except Exception as e:  # noqa: BLE001
        log("  ec probe err:", repr(e))
    finally:
        dev.close()


if __name__ == "__main__":
    ok = probe_pawnio()
    if ok:
        probe_cpu()
        probe_superio()
        probe_ec_ports()
    probe_storage()
    out = os.path.join(BASE, "probe_report.txt")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(LINES) + "\n")
    print("\nreport written:", out)
