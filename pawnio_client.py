r"""Minimal PawnIO client (ctypes) for direct hardware access on Windows.

PawnIO is a signed kernel driver that executes small sandboxed "Pawn" modules.
Protocol (from the open-source PawnIOLib / pawnio_um.h):
  device : \\?\GLOBALROOT\Device\PawnIO
  IOCTL  : CTL_CODE(41394, 0x821, METHOD_BUFFERED, FILE_ANY_ACCESS) -> load module blob
           CTL_CODE(41394, 0x841, METHOD_BUFFERED, FILE_ANY_ACCESS) -> execute function
  input  : 32-byte NUL-padded function name + array of unsigned 64-bit values
  output : array of unsigned 64-bit values; byte count reported by DeviceIoControl

Opening the device requires administrator rights (the driver is admin-only).
"""

from __future__ import annotations

import ctypes
import os
import struct
from ctypes import wintypes

DEVICE_PATH = r"\\?\GLOBALROOT\Device\PawnIO"

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_IOCTL_LOAD = 0xA1B22084
_IOCTL_EXEC = 0xA1B22104

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
]
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.DeviceIoControl.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
]
_k32.DeviceIoControl.restype = wintypes.BOOL
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL


class PawnIOError(RuntimeError):
    """Raised when the PawnIO device cannot be opened or a module call fails."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class PawnIO:
    """One open handle to the PawnIO driver with a single loaded module."""

    def __init__(self, module_path: str | None = None):
        self._handle = None
        h = _k32.CreateFileW(
            DEVICE_PATH,
            _GENERIC_READ | _GENERIC_WRITE,
            0x1 | 0x2,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not h or h == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise PawnIOError(
                "cannot open PawnIO device (err=%d; driver missing or process not elevated)" % err,
                err,
            )
        self._handle = h
        if module_path:
            self.load(module_path)

    def load(self, module_path: str) -> None:
        with open(module_path, "rb") as fh:
            blob = fh.read()
        if not blob:
            raise PawnIOError("empty module: %s" % module_path)
        buf = ctypes.create_string_buffer(blob, len(blob))
        written = wintypes.DWORD(0)
        ok = _k32.DeviceIoControl(
            self._handle, _IOCTL_LOAD, buf, len(blob), None, 0, ctypes.byref(written), None
        )
        if not ok:
            err = ctypes.get_last_error()
            raise PawnIOError("load module failed (%s) err=%d" % (os.path.basename(module_path), err), err)

    def execute(self, name: str, inputs=(), out_count: int = 0) -> list[int]:
        raw_name = name.encode("ascii")
        if len(raw_name) >= 32:
            raise PawnIOError("function name too long: %s" % name)
        args = [int(v) & 0xFFFFFFFFFFFFFFFF for v in inputs]
        payload = raw_name.ljust(32, b"\0") + struct.pack("<%dQ" % len(args), *args)
        inbuf = ctypes.create_string_buffer(payload, len(payload))
        written = wintypes.DWORD(0)
        if out_count > 0:
            outbuf = (ctypes.c_uint64 * out_count)()
            ok = _k32.DeviceIoControl(
                self._handle, _IOCTL_EXEC, inbuf, len(payload),
                outbuf, out_count * 8, ctypes.byref(written), None,
            )
        else:
            outbuf = None
            ok = _k32.DeviceIoControl(
                self._handle, _IOCTL_EXEC, inbuf, len(payload),
                None, 0, ctypes.byref(written), None,
            )
        if not ok:
            err = ctypes.get_last_error()
            raise PawnIOError("execute %s failed err=%d" % (name, err), err)
        n = min(out_count, written.value // 8)
        return [int(outbuf[i]) for i in range(n)] if n else []

    def close(self) -> None:
        if self._handle:
            _k32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
