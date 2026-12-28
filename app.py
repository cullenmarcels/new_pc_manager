#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC Monitor Workbench · desktop application entry

Interaction:
  Double-click exe → small window shows "Starting service…" → "Monitoring running" when ready
  Closing / minimizing hides the window to the notification tray while the service keeps running
  Tray right-click → Show Main Window (default, double-click same) / Open Monitor Page / Copy LAN Address / Change Port… / Exit
  Duplicate launch → restores the running instance's main window, shows an "Already Running" notice and exits
  Start with Windows → toggle in the main window / tray menu; prefers a scheduled task at logon with highest
                    privileges (no UAC), falls back to HKCU Run. Auto-start passes --autostart and stays in the tray
  Sensor retry → "Re-detect" at the bottom of Hardware Inventory (same in tray menu):
                installs a missing kernel driver automatically, re-probes unidentified GPUs / non-elevated runs without restart
"""
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser

import ui_i18n
from ui_i18n import tr

BG = "#0e1014"
CARD = "#171a21"
CARD2 = "#12151b"
LINE = "#2a2f3a"
ORANGE = "#ff8c1a"
ORANGE_HI = "#ffa64d"
INK = "#fff1e0"
TEXT = "#f5b46f"
MUTED = "#9aa1ab"
DIM = "#6f7784"
GREEN = "#4ade80"
AMBER = "#f5b942"
RED = "#ff6b6b"
BTN_DARK = "#1c212b"
BTN_DARK_HI = "#262c38"

APP_TITLE = "PC 工况监控台"
APP_SUB = "THERMAL · POWER · LOAD · NET"
APP_VER = "DESKTOP · v2.0"

MUTEX_NAME = "Local\\PC-Monitor-Workbench-Single"
SHOW_EVENT = "Local\\PC-Monitor-Workbench-Show"
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002

_k32 = None
_mutex = None


def _kernel32():
    global _k32
    if _k32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k.CreateEventW.restype = ctypes.c_void_p
        k.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p]
        k.OpenEventW.restype = ctypes.c_void_p
        k.OpenEventW.argtypes = [ctypes.c_uint, ctypes.c_bool, ctypes.c_wchar_p]
        k.SetEvent.argtypes = [ctypes.c_void_p]
        k.WaitForSingleObject.restype = ctypes.c_uint
        k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        _k32 = k
    return _k32


def acquire_single_instance():
    """Use a named mutex to detect a running instance. True means this process is the first instance."""
    global _mutex
    try:
        h = _kernel32().CreateMutexW(None, False, MUTEX_NAME)
        err = ctypes.get_last_error()
        if not h:
            return True  # Failure to create the mutex does not block startup
        _mutex = h
        return err != ERROR_ALREADY_EXISTS
    except Exception:
        return True


def signal_existing_instance():
    """Tell the running instance to show its main window (named event + window lookup fallback)."""
    try:
        k = _kernel32()
        ev = k.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT)
        if ev:
            k.SetEvent(ev)
            k.CloseHandle(ev)
    except Exception:
        pass
    try:
        u = ctypes.windll.user32
        hwnd = u.FindWindowW(None, APP_TITLE)
        if hwnd:
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
            u.keybd_event(0x12, 0, 0, 0)
            u.SetForegroundWindow(hwnd)
            u.keybd_event(0x12, 0, 2, 0)
    except Exception:
        pass


def _valid_port(p):
    try:
        p = int(p)
    except (TypeError, ValueError):
        return None
    return p if 1 <= p <= 65535 else None


def guess_port():
    for cand in (sys.argv[1] if len(sys.argv) > 1 else None, os.environ.get("PORT")):
        p = _valid_port(cand)
        if p:
            return p
    try:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        with open(os.path.join(base, "PC-Monitor", "config.json"), "r", encoding="utf-8") as fh:
            p = _valid_port(json.load(fh).get("port"))
        if p:
            return p
    except Exception:
        pass
    return 188


def probe_service():
    """Probe a running monitor service: returns {"port": int, "lan": str} or None."""
    port = guess_port()
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=1.2) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        if isinstance(d, dict) and d.get("app") == "pc-monitor-workbench":
            lan = d.get("lan") or []
            return {"port": port, "lan": (lan[0] if lan else "127.0.0.1")}
    except Exception:
        pass
    return None


def resource_path(rel):
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)


# --------------------------------------------------------------------------
# Start with Windows
# 1) Preferred: scheduled task 'PC-Monitor-Workbench', runs at logon with highest privileges (no UAC prompt);
# the exe has a requireAdministrator manifest and a Run entry would prompt UAC every logon, so it is not the primary path.
# 2) Fallback: HKCU\...\Run entry (when not elevated or task creation fails).
# Registered commands always include --autostart to start silently in the tray.
# --------------------------------------------------------------------------
AUTOSTART_TASK = "PC-Monitor-Workbench"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PC-Monitor-Workbench"


def _no_window_proc(cmd, timeout=12):
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return subprocess.run(
        cmd, capture_output=True, timeout=timeout, startupinfo=si,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def autostart_command():
    """Startup command registered for the current run mode (frozen exe vs. source)."""
    if getattr(sys, "frozen", False):
        return '"%s" --autostart' % os.path.abspath(sys.executable)
    exe = os.path.abspath(sys.executable)
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.isfile(pyw):
        exe = pyw
    return '"%s" "%s" --autostart' % (exe, os.path.abspath(__file__))


def _reg_get():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            v, _ = winreg.QueryValueEx(k, RUN_NAME)
            return v if isinstance(v, str) else None
    except Exception:
        return None


def _reg_set(cmd):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, cmd)


def _reg_del():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_NAME)
        return True
    except FileNotFoundError:
        return True
    except Exception:
        return False


def _task_exists():
    try:
        return _no_window_proc(["schtasks", "/Query", "/TN", AUTOSTART_TASK], timeout=8).returncode == 0
    except Exception:
        return False


def autostart_state():
    """Returns (enabled, method: 'task' | 'run' | '')."""
    run_cmd = _reg_get()
    task = _task_exists()
    if task:
        return True, "task"
    if run_cmd:
        return True, "run"
    return False, ""


def set_autostart(enable):
    """Enable / disable start with Windows. Returns (ok, method or error message)."""
    if not enable:
        reg_ok = _reg_del()
        task_removed = True
        try:
            r = _no_window_proc(["schtasks", "/Delete", "/TN", AUTOSTART_TASK, "/F"], timeout=8)
            if r.returncode != 0 and _task_exists():
                task_removed = False
        except Exception:
            task_removed = not _task_exists()
        if reg_ok and task_removed and not _task_exists() and not _reg_get():
            return True, "off"
        return False, "无法移除启动项（请确认以管理员身份运行程序后重试）"

    cmd = autostart_command()
    # 1) Scheduled task: highest privileges, no UAC prompt at logon
    try:
        r = _no_window_proc(["schtasks", "/Create", "/TN", AUTOSTART_TASK, "/TR", cmd,
                             "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"])
        if r.returncode == 0 and _task_exists():
            _reg_del()
            return True, "task"
    except Exception:
        pass
    # 2) Fall back to HKCU Run
    try:
        _reg_set(cmd)
        if _reg_get():
            return True, "run"
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    return False, "写入启动项失败"


def hms(seconds):
    seconds = max(0, int(seconds))
    return "%02d:%02d:%02d" % (seconds // 3600, seconds % 3600 // 60, seconds % 60)


class AlreadyRunningWindow:
    """Notice window shown on a second launch: the program is already running and its main window was restored."""

    def __init__(self, info=None):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
        import tkinter as tk
        from tkinter import font as tkfont
        self.tk = tk
        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.info = info or {}
        self.scale = 1.0
        try:
            dpi = float(self.root.winfo_fpixels("1i"))
            self.scale = max(1.0, dpi / 96.0)
            self.root.tk.call("tk", "scaling", dpi / 72.0)
        except Exception:
            pass
        fams = set(tkfont.families(self.root))
        self.f_ui = next((f for f in ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Segoe UI") if f in fams), "Segoe UI")
        self.f_mono = next((f for f in ("Cascadia Mono", "Consolas", "JetBrains Mono", "Courier New") if f in fams), "Consolas")
        self._img = None
        self._build()
        try:
            ico = resource_path(os.path.join("assets", "pcmon.ico"))
            if os.path.isfile(ico):
                self.root.iconbitmap(ico)
        except Exception:
            pass

    def S(self, v):
        return int(round(v * self.scale))

    def _font(self, kind, size, bold=False):
        fam = self.f_ui if kind == "ui" else self.f_mono
        size = int(round(size))
        return (fam, size, "bold") if bold else (fam, size)

    def _build(self):
        tk = self.tk
        S = self.S
        W = S(438)
        inner = W - S(26) * 2
        rf = tk.Frame(self.root, bg=BG)
        rf.pack(fill="both", expand=True, padx=S(26), pady=S(20))

        # Top bar
        head = tk.Frame(rf, bg=BG)
        head.pack(fill="x")
        left = tk.Frame(head, bg=BG)
        left.pack(side="left", anchor="w")
        row = tk.Frame(left, bg=BG)
        row.pack(anchor="w")
        try:
            png = resource_path(os.path.join("assets", "pcmon.png"))
            if os.path.isfile(png):
                self._img = tk.PhotoImage(file=png)
                f = max(1, int(round(self._img.width() / float(S(26)))))
                self._img_s = self._img.subsample(f, f)
                tk.Label(row, image=self._img_s, bg=BG, bd=0).pack(side="left", padx=(0, S(9)))
        except Exception:
            self._img = None
        tk.Label(row, text=APP_TITLE, font=self._font("ui", 13, True), bg=BG, fg=INK).pack(side="left")
        tk.Label(left, text=APP_SUB, font=self._font("mono", 8), bg=BG, fg=DIM).pack(anchor="w", pady=(S(5), 0))
        tk.Label(head, text=APP_VER, font=self._font("mono", 8), bg=BG, fg=DIM).pack(side="right", anchor="n", pady=(S(4), 0))
        self.lbl_lang = tk.Label(head, text="语言 ▾", font=self._font("ui", 8), bg=BG, fg=MUTED, cursor="hand2")
        self.lbl_lang.pack(side="right", anchor="n", padx=(0, S(10)), pady=(S(4), 0))
        self.lbl_lang.bind("<Button-1>", self._popup_lang)
        tk.Frame(rf, bg=LINE, height=1).pack(fill="x", pady=(S(15), S(16)))

        # Status area
        st = tk.Frame(rf, bg=BG)
        st.pack(fill="x")
        dot = tk.Canvas(st, width=S(20), height=S(20), bg=BG, highlightthickness=0, bd=0)
        dot.pack(side="left", anchor="n", pady=(S(4), 0))
        r = S(6)
        dot.create_oval(S(10) - r - S(4), S(10) - r - S(4), S(10) + r + S(4), S(10) + r + S(4),
                        outline="#4a3d17", width=S(2))
        dot.create_oval(S(10) - r, S(10) - r, S(10) + r, S(10) + r, fill=AMBER, outline="")
        st_r = tk.Frame(st, bg=BG)
        st_r.pack(side="left", fill="x", expand=True, padx=(S(6), 0))
        tk.Label(st_r, text="程序已在运行", font=self._font("ui", 17, True), bg=BG, fg=INK, anchor="w").pack(anchor="w")
        tk.Label(st_r, text="监控服务已在后台运行，无需重复启动；已为你唤起主窗口。",
                 font=self._font("ui", 9), bg=BG, fg=MUTED, anchor="w", justify="left",
                 wraplength=inner - S(30)).pack(anchor="w", pady=(S(5), 0))

        # Running service addresses
        port = self.info.get("port")
        if port:
            card = tk.Frame(rf, bg=CARD2, highlightbackground=LINE, highlightthickness=1)
            card.pack(fill="x", pady=(S(16), 0))
            cin = tk.Frame(card, bg=CARD2)
            cin.pack(fill="x", padx=S(15), pady=S(12))
            cin.grid_columnconfigure(1, weight=1)
            tk.Label(cin, text="局域网访问", font=self._font("ui", 9), bg=CARD2, fg=MUTED).grid(
                row=0, column=0, sticky="w", padx=(0, S(12)))
            tk.Label(cin, text="http://%s:%d/" % (self.info.get("lan") or "127.0.0.1", port),
                     font=self._font("mono", 12, True), bg=CARD2, fg=ORANGE, anchor="w").grid(
                row=0, column=1, sticky="w")
        else:
            tk.Label(rf, text="未能读取到运行中服务的地址，可在任务栏托盘图标右键 → 显示主窗口查看。",
                     font=self._font("ui", 9), bg=BG, fg=DIM, anchor="w", justify="left",
                     wraplength=inner).pack(anchor="w", pady=(S(14), 0))

        # Buttons
        btns = tk.Frame(rf, bg=BG)
        btns.pack(fill="x", pady=(S(16), 0))

        def mk(text, cmd, primary=False):
            return tk.Button(
                btns, text=text, command=cmd, bd=0, relief="flat", highlightthickness=0,
                font=self._font("ui", 10, True), cursor="hand2",
                bg=ORANGE if primary else BTN_DARK,
                fg="#1a1206" if primary else TEXT,
                activebackground=ORANGE_HI if primary else BTN_DARK_HI,
                activeforeground="#1a1206" if primary else INK,
                disabledforeground="#5a5148" if primary else "#5b626e",
                padx=S(16), pady=S(7),
            )

        self.btn_open = mk("打开监控页面", self._open, primary=True)
        self.btn_open.pack(side="left")
        if not port:
            self.btn_open.configure(state="disabled", bg="#3a2a15")
        mk("知道了", self._close).pack(side="left", padx=(S(9), 0))

        # Footer hint
        tk.Frame(rf, bg=LINE, height=1).pack(fill="x", pady=(S(16), S(11)))
        tk.Label(rf, text="关闭此提示不会影响正在运行的服务。\n需要退出监控时：右键任务栏托盘图标 → 退出。",
                 font=self._font("ui", 9), bg=BG, fg=DIM, anchor="w", justify="left",
                 wraplength=inner).pack(fill="x")

        self.root.bind("<Escape>", lambda e: self._close())
        self.root.bind("<Return>", lambda e: self._open())
        self._i18n = ui_i18n.WidgetTranslator()
        self._i18n.refresh(self.root)

        # Center + briefly topmost
        try:
            self.root.update_idletasks()
            w = max(W, self.root.winfo_reqwidth())
            h = self.root.winfo_reqheight() + S(2)
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 2 - S(60))
            self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
            self.root.attributes("-topmost", True)
            self.root.after(200, self.root.lift)
            self.root.after(1800, lambda: self.root.attributes("-topmost", False))
            self.root.after(250, self.root.focus_force)
        except Exception:
            pass

    def _open(self):
        port = self.info.get("port")
        if port:
            try:
                webbrowser.open("http://127.0.0.1:%d/" % port)
            except Exception:
                pass

    def _close(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        try:
            self.root.mainloop()
        except Exception:
            pass


STATE_COLORS = {"ok": GREEN, "warn": AMBER, "bad": RED, "na": DIM, "plain": DIM}


class HwWindow:
    """Hardware Inventory panel: lists detected hardware and data-channel status, with reasons and next steps when unavailable."""

    def __init__(self, app):
        self.app = app
        tk = app.tk
        S = app.S
        self.top = tk.Toplevel(app.root)
        self.top.title(APP_TITLE + " · 硬件识别")
        self.top.configure(bg=BG)
        self.top.resizable(False, False)
        try:
            ico = resource_path(os.path.join("assets", "pcmon.ico"))
            if os.path.isfile(ico):
                self.top.iconbitmap(ico)
        except Exception:
            pass
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.top.bind("<Escape>", lambda ev: self.close())
        self._w = S(600)
        rf = tk.Frame(self.top, bg=BG)
        rf.pack(fill="both", expand=True, padx=S(22), pady=S(18))
        self.body = tk.Frame(rf, bg=BG)
        self.body.pack(fill="x")
        foot = tk.Frame(rf, bg=BG)
        foot.pack(fill="x", pady=(S(14), 0))
        self.btn_retry = app._mk_btn(foot, "重新检测", self._on_retry, primary=True, padx=14, pady=6)
        self.btn_retry.pack(side="left")
        self.btn_diag = app._mk_btn(foot, "导出诊断报告", self._on_diag, padx=12, pady=6)
        self.btn_diag.pack(side="left", padx=(S(8), 0))
        self.btn_close = app._mk_btn(foot, "关闭", self.close, padx=12, pady=6)
        self.btn_close.pack(side="left", padx=(S(8), 0))
        self.msg = tk.Label(rf, text="", font=app._font("ui", 9), bg=BG, fg=MUTED, anchor="w",
                            justify="left", wraplength=self._w - S(44))
        self.msg.pack(anchor="w", pady=(S(9), 0))
        app._i18n.refresh(self.top)
        self.refresh()

    # ---- Data
    def refresh(self):
        sv = self.app.sv
        if sv is None or not hasattr(sv, "collect_inventory"):
            self._msg("服务尚未就绪，请稍后再试。", AMBER)
            return
        try:
            inv = sv.collect_inventory()
        except Exception as e:  # noqa: BLE001
            self._msg("读取硬件信息失败：%s" % str(e)[:80], RED)
            return
        try:
            self._render(inv)
            self._sync_btn()
        except Exception as e:  # noqa: BLE001
            self._msg("显示失败：%s" % str(e)[:80], RED)

    def _sync_btn(self):
        """Footer button label follows state: when the kernel driver is missing it clearly offers to install it first."""
        if self.app.retry_busy:
            self.btn_retry.configure(state="disabled", text="正在检测…")
        elif (not self.app._pawnio_ok) and self.app._pawnio_reason == "no_driver":
            self.btn_retry.configure(state="normal", text="安装驱动并重试")
        else:
            self.btn_retry.configure(state="normal", text="重新检测")

    def _msg(self, text, color=MUTED):
        try:
            self.msg.configure(text=text or "", fg=color)
        except Exception:
            pass

    # ---- Rendering
    def _render(self, inv):
        app = self.app
        tk, S = app.tk, app.S
        body = self.body
        for w in body.winfo_children():
            w.destroy()
        inner = self._w - S(44)

        head = tk.Frame(body, bg=BG)
        head.pack(fill="x")
        tk.Label(head, text="硬件识别", font=app._font("ui", 14, True), bg=BG, fg=INK).pack(side="left")
        issues = inv.get("issues") or 0
        tk.Label(head, text=inv.get("summary") or "", font=app._font("ui", 9, True), bg=BG,
                 fg=GREEN if issues == 0 else AMBER).pack(side="right", anchor="n", pady=(S(5), 0))
        tk.Label(body, text="%s · %s · %s" % (
            inv.get("host") or "PC", inv.get("os") or "Windows",
            "管理员权限" if inv.get("admin") else "标准用户（未提权）"),
            font=app._font("ui", 9), bg=BG, fg=MUTED, anchor="w").pack(anchor="w", pady=(S(4), 0))
        tk.Frame(body, bg=LINE, height=1).pack(fill="x", pady=(S(12), 0))

        for g in inv.get("groups") or []:
            tk.Label(body, text=g.get("title") or "", font=app._font("ui", 9, True), bg=BG, fg=ORANGE,
                     anchor="w").pack(anchor="w", pady=(S(11), S(3)))
            grid = tk.Frame(body, bg=BG)
            grid.pack(fill="x")
            grid.grid_columnconfigure(1, minsize=S(86))
            grid.grid_columnconfigure(2, weight=1)
            for ri, r in enumerate(g.get("rows") or []):
                st = r.get("s") or "plain"
                col = STATE_COLORS.get(st, DIM)
                if st in ("ok", "warn", "bad"):
                    dot_t, dot_f = "●", app._font("ui", 8)
                else:
                    dot_t, dot_f = "·", app._font("ui", 10)
                tk.Label(grid, text=dot_t, font=dot_f, bg=BG, fg=col, width=2, anchor="w").grid(
                    row=ri, column=0, sticky="nw", pady=(S(4), 0), padx=(0, S(2)))
                tk.Label(grid, text=r.get("k") or "", font=app._font("ui", 9), bg=BG, fg=MUTED,
                         anchor="w").grid(row=ri, column=1, sticky="nw", padx=(0, S(8)), pady=(S(3), 0))
                vfg = {"ok": INK, "plain": INK, "warn": AMBER, "bad": "#ff9c9c", "na": DIM}.get(st, INK)
                tk.Label(grid, text=r.get("v") or "—", font=app._font("ui", 9), bg=BG, fg=vfg,
                         anchor="w", justify="left", wraplength=inner - S(112)).grid(
                    row=ri, column=2, sticky="nw", pady=(S(3), 0))
        app._i18n.refresh(self.top)
        self._fit()

    def _fit(self):
        S = self.app.S
        try:
            self.top.update_idletasks()
            w = self._w
            h = self.top.winfo_reqheight() + S(2)
            root = self.app.root
            rx, ry = root.winfo_rootx(), root.winfo_rooty()
            rw, rh = root.winfo_width(), root.winfo_height()
            x = rx + (rw - w) // 2
            y = ry + (rh - h) // 2
            sw, sh = self.top.winfo_screenwidth(), self.top.winfo_screenheight()
            x = max(S(8), min(x, sw - w - S(8)))
            y = max(S(8), min(y, sh - h - S(40)))
            self.top.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass

    # ---- Actions
    def _on_retry(self):
        if self.app.retry_busy:
            return
        self._msg("正在重新检测传感器（缺少内核驱动时会先自动安装）…", MUTED)
        try:
            self.btn_retry.configure(state="disabled", text="正在检测…")
        except Exception:
            pass
        self.app._on_retry()

    def _on_diag(self):
        self._msg("正在生成诊断报告…", MUTED)
        self.app._export_diag()

    def close(self):
        try:
            if self.app.hw_win is self:
                self.app.hw_win = None
        except Exception:
            pass
        try:
            self.top.destroy()
        except Exception:
            pass


class MonitorApp:
    def __init__(self):
        self._enable_dpi()
        import tkinter as tk
        from tkinter import font as tkfont
        self.tk = tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_TITLE)
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.q = queue.Queue()
        self.sv = None
        self.httpd = None
        self.state = "starting"
        self.port = 188
        self.port_applying = False
        self.url_lan = ""
        self.url_local = ""
        self.base_detail = ""
        self.started_at = None
        self.hidden = False
        self.hint_notified = False
        self._dot_phase = 0
        self.icon = None
        self._menu = None
        self.hw_win = None
        self.autostart_on = False
        self.autostart_method = ""
        self.autostart_busy = False
        self.retry_busy = False
        self._pawnio_ok = False
        self._gpu_ok = False
        self._pawnio_reason = None
        self._pawnio_error = None
        self.start_hidden = ("--autostart" in sys.argv) or ("--minimized" in sys.argv)
        try:
            import server as _sv
            self.sv = _sv
            self.port = int(_sv.PORT)
        except Exception:
            self.sv = None

        # DPI scaling and fonts
        self.dpi = 96.0
        try:
            self.dpi = float(self.root.winfo_fpixels("1i"))
        except Exception:
            pass
        self.scale = max(1.0, self.dpi / 96.0)
        try:
            self.root.tk.call("tk", "scaling", self.dpi / 72.0)
        except Exception:
            pass
        fams = set(tkfont.families(self.root))
        self.f_ui = next((f for f in ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Segoe UI") if f in fams), "Segoe UI")
        self.f_mono = next((f for f in ("Cascadia Mono", "Consolas", "JetBrains Mono", "Courier New") if f in fams), "Consolas")

        try:
            ui_i18n.set_lang(ui_i18n.load_saved_lang())
        except Exception:
            pass
        self.lang = ui_i18n.get_lang()
        self._i18n = ui_i18n.WidgetTranslator()
        self._build_window()
        self._i18n.refresh(self.root)
        self._init_tray()
        self._bind()
        self._start_show_watcher()
        self.root.after(80, self._pump)
        self.root.after(120, self._animate)
        self.root.after(600, self._update_live)
        if self.start_hidden:
            # Start with Windows: tray only, no main window
            self.hidden = True
        else:
            self.root.deiconify()
            self.root.after(120, self._fit_window)
        self._start_worker()
        threading.Thread(target=self._autostart_probe, daemon=True, name="pcmon-autostart").start()

    # ---- Appearance
    @staticmethod
    def _enable_dpi():
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    def S(self, v):
        return int(round(v * self.scale))

    def _font(self, kind, size, bold=False):
        fam = self.f_ui if kind == "ui" else self.f_mono
        size = int(round(size))
        return (fam, size, "bold") if bold else (fam, size)

    def _mk_btn(self, parent, text, cmd, primary=False, padx=16, pady=7):
        tk = self.tk
        S = self.S
        return tk.Button(
            parent, text=text, command=cmd, bd=0, relief="flat", highlightthickness=0,
            font=self._font("ui", 10, True), cursor="hand2",
            bg=ORANGE if primary else BTN_DARK,
            fg="#1a1206" if primary else TEXT,
            activebackground=ORANGE_HI if primary else BTN_DARK_HI,
            activeforeground="#1a1206" if primary else INK,
            disabledforeground="#5a5148" if primary else "#5b626e",
            padx=S(padx), pady=S(pady),
        )

    def _build_window(self):
        tk = self.tk
        S = self.S
        W = S(456)
        inner = W - S(26) * 2

        root_frame = tk.Frame(self.root, bg=BG)
        root_frame.pack(fill="both", expand=True, padx=S(26), pady=S(20))

        # ---- Top bar: icon + title + version
        head = tk.Frame(root_frame, bg=BG)
        head.pack(fill="x")
        left = tk.Frame(head, bg=BG)
        left.pack(side="left", anchor="w")
        title_row = tk.Frame(left, bg=BG)
        title_row.pack(anchor="w")
        self._icon_img = None
        try:
            ico_png = resource_path(os.path.join("assets", "pcmon.png"))
            if os.path.isfile(ico_png):
                self._icon_img = tk.PhotoImage(file=ico_png)
                f = max(1, int(round(self._icon_img.width() / float(S(26)))))
                self._icon_small = self._icon_img.subsample(f, f)
                tk.Label(title_row, image=self._icon_small, bg=BG, bd=0).pack(side="left", padx=(0, S(9)))
        except Exception:
            self._icon_img = None
        tk.Label(title_row, text=APP_TITLE, font=self._font("ui", 13, True), bg=BG, fg=INK).pack(side="left")
        tk.Label(left, text=APP_SUB, font=self._font("mono", 8), bg=BG, fg=DIM).pack(anchor="w", pady=(S(5), 0))
        tk.Label(head, text=APP_VER, font=self._font("mono", 8), bg=BG, fg=DIM).pack(side="right", anchor="n", pady=(S(4), 0))

        tk.Frame(root_frame, bg=LINE, height=1).pack(fill="x", pady=(S(15), S(16)))

        # Status area
        st = tk.Frame(root_frame, bg=BG)
        st.pack(fill="x")
        self.dot = tk.Canvas(st, width=S(20), height=S(20), bg=BG, highlightthickness=0, bd=0)
        self.dot.pack(side="left", anchor="n", pady=(S(4), 0))
        self.dot_r = S(6)
        self.dot_item = self.dot.create_oval(
            S(10) - self.dot_r, S(10) - self.dot_r, S(10) + self.dot_r, S(10) + self.dot_r,
            fill=ORANGE, outline="")
        self.dot_ring = self.dot.create_oval(
            S(10) - self.dot_r - S(4), S(10) - self.dot_r - S(4),
            S(10) + self.dot_r + S(4), S(10) + self.dot_r + S(4),
            outline="", width=S(2))
        st_r = tk.Frame(st, bg=BG)
        st_r.pack(side="left", fill="x", expand=True, padx=(S(6), 0))
        self.lbl_status = tk.Label(st_r, text="服务启动中…", font=self._font("ui", 17, True), bg=BG, fg=INK, anchor="w")
        self.lbl_status.pack(anchor="w")
        self.lbl_detail = tk.Label(st_r, text="正在准备运行环境…", font=self._font("ui", 9), bg=BG, fg=MUTED,
                                   anchor="w", justify="left", wraplength=inner - S(30))
        self.lbl_detail.pack(anchor="w", pady=(S(5), 0))
        # Live CPU current frequency (refreshed every second from collector snapshot; same source as the page CPU card)
        self.lbl_live = tk.Label(st_r, text="CPU 当前频率 —", font=self._font("mono", 10, True), bg=BG, fg=ORANGE,
                                 anchor="w")
        self.lbl_live.pack(anchor="w", pady=(S(6), 0))

        # ---- Address card
        card = tk.Frame(root_frame, bg=CARD2, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", pady=(S(16), 0))
        card_in = tk.Frame(card, bg=CARD2)
        card_in.pack(fill="x", padx=S(15), pady=S(12))
        card_in.grid_columnconfigure(1, weight=1)
        tk.Label(card_in, text="局域网访问", font=self._font("ui", 9), bg=CARD2, fg=MUTED).grid(
            row=0, column=0, sticky="w", padx=(0, S(12)))
        self.lbl_lan = tk.Label(card_in, text="等待服务启动…", font=self._font("mono", 13, True), bg=CARD2, fg=DIM, anchor="w")
        self.lbl_lan.grid(row=0, column=1, sticky="w")
        tk.Label(card_in, text="本机访问", font=self._font("ui", 9), bg=CARD2, fg=DIM).grid(
            row=1, column=0, sticky="w", padx=(0, S(12)), pady=(S(7), 0))
        self.lbl_local = tk.Label(card_in, text="—", font=self._font("mono", 10), bg=CARD2, fg=DIM, anchor="w")
        self.lbl_local.grid(row=1, column=1, sticky="w", pady=(S(7), 0))
        # ---- Port setting row
        tk.Label(card_in, text="服务端口", font=self._font("ui", 9), bg=CARD2, fg=MUTED).grid(
            row=2, column=0, sticky="w", padx=(0, S(12)), pady=(S(10), 0))
        port_row = tk.Frame(card_in, bg=CARD2)
        port_row.grid(row=2, column=1, sticky="w", pady=(S(10), 0))
        self.var_port = tk.StringVar(value=str(self.port))
        vcmd = (self.root.register(lambda s: s == "" or (s.isdigit() and len(s) <= 5)), "%P")
        self.ent_port = tk.Entry(
            port_row, textvariable=self.var_port, width=6, font=self._font("mono", 11, True),
            bg="#0b0d11", fg=INK, insertbackground=ORANGE, selectbackground=ORANGE, selectforeground="#1a1206",
            relief="flat", bd=0, highlightthickness=1, highlightbackground=LINE, highlightcolor=ORANGE,
            justify="center", validate="key", validatecommand=vcmd,
        )
        self.ent_port.pack(side="left", ipady=S(3))
        self.ent_port.bind("<Return>", lambda ev: self._apply_port())
        self.btn_port = self._mk_btn(port_row, "保存并切换", self._apply_port, padx=11, pady=4)
        self.btn_port.pack(side="left", padx=(S(8), 0))
        tk.Label(port_row, text="1–65535", font=self._font("mono", 8), bg=CARD2, fg=DIM).pack(
            side="left", padx=(S(9), 0))
        self.lbl_port = tk.Label(
            card_in, text="修改后立即生效并自动记住；其他设备需用新端口的地址访问。",
            font=self._font("ui", 9), bg=CARD2, fg=DIM, anchor="w", justify="left",
            wraplength=inner - S(30))
        self.lbl_port.grid(row=3, column=0, columnspan=2, sticky="w", pady=(S(9), 0))
        # ---- Start with Windows toggle row
        tk.Label(card_in, text="随 Windows 启动", font=self._font("ui", 9), bg=CARD2, fg=MUTED).grid(
            row=4, column=0, sticky="w", padx=(0, S(12)), pady=(S(10), 0))
        auto_row = tk.Frame(card_in, bg=CARD2)
        auto_row.grid(row=4, column=1, sticky="w", pady=(S(10), 0))
        sw_h = S(22)
        self.sw_canvas = tk.Canvas(auto_row, width=S(40), height=sw_h, bg=CARD2, highlightthickness=0,
                                   bd=0, cursor="hand2")
        self.sw_canvas.pack(side="left")
        self.sw_canvas.bind("<Button-1>", lambda ev: self._toggle_autostart())
        self.lbl_switch = tk.Label(auto_row, text="已关闭", font=self._font("ui", 9, True), bg=CARD2,
                                   fg=DIM, cursor="hand2")
        self.lbl_switch.pack(side="left", padx=(S(8), 0))
        self.lbl_switch.bind("<Button-1>", lambda ev: self._toggle_autostart())
        self.lbl_auto = tk.Label(
            card_in, text="开启后：登录 Windows 自动在后台启动服务，不弹窗口，可随时关闭。",
            font=self._font("ui", 9), bg=CARD2, fg=DIM, anchor="w", justify="left",
            wraplength=inner - S(30))
        self.lbl_auto.grid(row=5, column=0, columnspan=2, sticky="w", pady=(S(9), 0))
        self._draw_switch()

        # ---- Sensor access status (right-side Hardware Inventory opens the hardware/channel diagnostic panel)
        sensor_row = tk.Frame(root_frame, bg=BG)
        sensor_row.pack(fill="x", pady=(S(11), 0))
        self.lbl_hw_link = tk.Label(sensor_row, text="硬件识别 ›", font=self._font("ui", 9, True),
                                    bg=BG, fg=ORANGE, cursor="hand2")
        self.lbl_hw_link.pack(side="right", anchor="n", padx=(S(10), 0))
        self.lbl_hw_link.bind("<Button-1>", lambda ev: self._show_hw())
        self.lbl_hw_link.bind("<Enter>", lambda ev: self.lbl_hw_link.configure(fg=ORANGE_HI))
        self.lbl_hw_link.bind("<Leave>", lambda ev: self.lbl_hw_link.configure(fg=ORANGE))
        self.lbl_sensors = tk.Label(sensor_row, text="正在探测传感器…", font=self._font("ui", 9), bg=BG, fg=DIM,
                                    anchor="w", justify="left", wraplength=inner - S(70))
        self.lbl_sensors.pack(side="left", fill="x", expand=True)

        # ---- Button row
        btns = tk.Frame(root_frame, bg=BG)
        btns.pack(fill="x", pady=(S(16), 0))

        self.btn_open = self._mk_btn(btns, "打开监控页面", self._open_page, primary=True)
        self.btn_open.pack(side="left")
        self.btn_open.configure(state="disabled", bg="#3a2a15")
        self.btn_copy = self._mk_btn(btns, "复制局域网地址", self._copy_url)
        self.btn_copy.pack(side="left", padx=(S(9), 0))
        self.btn_hide = self._mk_btn(btns, "最小化到托盘", self._hide_to_tray)
        self.btn_hide.pack(side="left", padx=(S(9), 0))

        # Footer hint
        tk.Frame(root_frame, bg=LINE, height=1).pack(fill="x", pady=(S(16), S(11)))
        tk.Label(
            root_frame,
            text="关闭或最小化窗口不会停止服务，程序会缩到右下角托盘继续运行。\n需要彻底退出时：右键任务栏托盘图标 → 退出。",
            font=self._font("ui", 9), bg=BG, fg=DIM, anchor="w", justify="left", wraplength=inner, pady=0,
        ).pack(fill="x")

        # ---- Size and centering (recalibrated after showing to avoid height shortfalls from font metrics)
        self._win_w = W
        self._fit_window()
        try:
            ico = resource_path(os.path.join("assets", "pcmon.ico"))
            if os.path.isfile(ico):
                self.root.iconbitmap(ico)
        except Exception:
            pass

    def _popup_lang(self, ev=None):
        tk = self.tk
        try:
            m = tk.Menu(self.root, tearoff=0, bg=CARD, fg=INK, activebackground=ORANGE,
                        activeforeground="#1a1206", bd=0)
            cur = ui_i18n.get_lang()
            for code, label in (("zh-CN", "简体中文"), ("zh-Hant", "繁體中文"), ("en", "English")):
                m.add_command(label=("● " if cur == code else "   ") + label,
                              command=lambda c=code: self._set_lang(c))
            x = ev.x_root if ev is not None else self.lbl_lang.winfo_rootx()
            y = ev.y_root if ev is not None else self.lbl_lang.winfo_rooty() + self.lbl_lang.winfo_height()
            m.tk_popup(x, y)
        except Exception:
            pass

    def _set_lang(self, code):
        code = ui_i18n.set_lang(code)
        self.lang = code
        if self.sv is not None:
            try:
                self.sv.save_config({"lang": code})
            except Exception:
                pass
        try:
            self._i18n.refresh(self.root)
            if self.hw_win is not None:
                self.hw_win.refresh()
            self._rebuild_tray()
        except Exception:
            pass

    def _fit_window(self, recenter=True):
        """Recompute window size from content; recenter=False keeps the top-left position (used when status text grows)."""
        try:
            self.root.update_idletasks()
            w = max(self._win_w, self.root.winfo_reqwidth())
            h = self.root.winfo_reqheight() + self.S(2)
            if recenter:
                sw = self.root.winfo_screenwidth()
                sh = self.root.winfo_screenheight()
                x = max(0, (sw - w) // 2)
                y = max(0, (sh - h) // 2 - self.S(60))
            else:
                x, y = self.root.winfo_x(), self.root.winfo_y()
            self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass

    # ---- Sensor retry
    def _reason_label(self, reason):
        sv = self.sv
        if sv is not None and hasattr(sv, "describe_pawnio_reason"):
            return sv.describe_pawnio_reason(reason)
        return {"no_driver": "内核驱动未安装", "not_admin": "未以管理员权限运行",
                "module": "内核驱动加载失败"}.get(reason, "CPU 温度读取不可用")

    def _on_retry(self):
        if self.retry_busy or self.sv is None or self.state != "running":
            return
        self.retry_busy = True
        need_install = (not self._pawnio_ok) and (self._pawnio_reason == "no_driver")
        if self.hw_win is not None:
            try:
                self.hw_win._msg(
                    "正在安装内核驱动（约需 5–20 秒）…" if need_install else "正在重新检测传感器…",
                    MUTED)
                self.hw_win._sync_btn()
            except Exception:
                pass
        threading.Thread(target=self._retry_worker, args=(need_install,), daemon=True,
                         name="pcmon-retry").start()

    def _retry_worker(self, install):
        try:
            res = self.sv.COLLECTOR.retry_sensors(install_driver=install)
        except Exception:  # noqa: BLE001
            res = {"error": traceback.format_exc(limit=2)}
        self._post({"retry_result": True, "install": install, "res": res})

    def _retry_done(self, evt):
        self.retry_busy = False
        res = evt.get("res") or {}
        if res.get("error"):
            last = str(res["error"]).strip().splitlines()[-1][:90]
            self._tray(notify=("重新检测失败：" + last, APP_TITLE))
            self._hw_after_retry(False, "重试失败：%s" % last)
            return
        pinfo = res.get("pawnio") or {}
        gi = res.get("gpu") or {}
        pdh = bool((res.get("pdh") or {}).get("ok", True))
        pawn = bool(pinfo.get("ok"))
        gpu = bool(gi.get("ok"))
        self._pawnio_ok, self._gpu_ok = pawn, gpu
        self._pawnio_reason = pinfo.get("reason")
        self._pawnio_error = pinfo.get("error")
        sensors = [("CPU 温度", pawn, 1), ("封装功耗", pawn, 1), ("GPU", gpu, 1),
                   ("内存·磁盘", pdh, 1), ("网速·带宽", pdh, 1)]
        all_ok = all(ok for _, ok, _ in sensors)
        parts = [("✓ " if ok else "— ") + name for name, ok, _ in sensors]
        try:
            self.lbl_sensors.configure(text="  ".join(parts), fg=GREEN if all_ok else AMBER)
        except Exception:
            pass
        if pawn:
            self.base_detail = "硬件直读已就绪，数据每秒刷新"
            try:
                self.lbl_detail.configure(
                    text=self.base_detail + " · 已运行 " + hms(time.time() - (self.started_at or time.time())), fg=MUTED)
            except Exception:
                pass
        msgs = []
        if evt.get("install"):
            detail = (res.get("installDetail") or "").strip()
            if pawn:
                msgs.append("内核驱动已就绪，CPU 温度 / 封装功耗已恢复")
            elif res.get("installed"):
                msgs.append("驱动安装已执行，但传感器仍不可用" + ("（%s）" % detail if detail else ""))
            else:
                msgs.append("驱动安装未成功" + ("：%s" % detail if detail else ""))
        elif pawn:
            msgs.append("CPU 温度 / 封装功耗已就绪")
        else:
            msgs.append("CPU 温度仍不可用（%s）" % self._reason_label(self._pawnio_reason))
        if gpu:
            msgs.append("GPU 已识别" + ("：" + gi.get("name") if gi.get("name") else ""))
        else:
            adl_err = ((gi.get("adl") or {}).get("error") or "").strip()
            msgs.append("GPU 仍未识别" + ("（%s）" % adl_err[:60] if adl_err else ""))
        text = " · ".join(msgs)
        ok_all = pawn and gpu
        try:
            self._tray(notify=(text, APP_TITLE))
        except Exception:
            pass
        self._hw_after_retry(ok_all, "检测完成：" + text)

    def _export_diag(self):
        if self.sv is None or self.state != "running":
            self._tray(notify=("服务尚未就绪，稍后再试。", APP_TITLE))
            return
        if self.hw_win is not None:
            try:
                self.hw_win._msg("正在生成诊断报告…", MUTED)
            except Exception:
                pass
        threading.Thread(target=self._diag_worker, daemon=True, name="pcmon-diag").start()

    def _diag_worker(self):
        try:
            text = self.sv.build_diagnostics()
            base = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
            path = os.path.join(base, "pc-monitor-diagnostics.txt")
            try:
                with open(path, "w", encoding="utf-8-sig") as fh:
                    fh.write(text)
            except OSError:
                base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "PC-Monitor")
                os.makedirs(base, exist_ok=True)
                path = os.path.join(base, "pc-monitor-diagnostics.txt")
                with open(path, "w", encoding="utf-8-sig") as fh:
                    fh.write(text)
            self._post({"diag_result": True, "ok": True, "path": path})
        except Exception as e:  # noqa: BLE001
            self._post({"diag_result": True, "ok": False, "error": str(e)})

    def _diag_done(self, evt):
        if evt.get("ok"):
            path = evt.get("path") or ""
            self._tray(notify=("诊断报告已保存：\n" + path, APP_TITLE))
            if self.hw_win is not None:
                try:
                    self.hw_win._msg("诊断报告已保存：" + path, GREEN)
                except Exception:
                    pass
        else:
            err = "生成诊断报告失败：%s" % (evt.get("error") or "")[:80]
            self._tray(notify=(err, APP_TITLE))
            if self.hw_win is not None:
                try:
                    self.hw_win._msg(err, RED)
                except Exception:
                    pass

    # ---- Start with Windows
    def _draw_switch(self):
        c = getattr(self, "sw_canvas", None)
        if c is None:
            return
        try:
            S = self.S
            w, h = S(40), S(22)
            on = bool(self.autostart_on)
            color = ORANGE if on else "#2b303b"
            r = h / 2.0
            c.delete("all")
            c.create_oval(0, 0, h, h, fill=color, outline=color)
            c.create_oval(w - h, 0, w, h, fill=color, outline=color)
            c.create_rectangle(r, 0, w - r, h, fill=color, outline=color)
            pad = S(3)
            kr = r - pad
            cx = (w - r) if on else r
            cy = r
            c.create_oval(cx - kr, cy - kr, cx + kr, cy + kr,
                          fill="#fff6ea" if on else "#8b93a0", outline="")
            self.lbl_switch.configure(text="已开启" if on else "已关闭", fg=ORANGE if on else DIM)
        except Exception:
            pass

    def _auto_hint(self, text=None, color=DIM):
        try:
            if text is not None:
                self.lbl_auto.configure(text=text, fg=color)
            self.root.after(20, lambda: self._fit_window(False))
        except Exception:
            pass

    def _autostart_probe(self):
        """Query whether Start with Windows is enabled in the background; refresh automatically if the path changed (e.g. exe moved)."""
        try:
            on, method = autostart_state()
            self._post({"autostart_state": True, "on": on, "method": method})
            if on:
                cmd = autostart_command()
                if method == "run" and _reg_get() != cmd:
                    _reg_set(cmd)
                elif method == "task":
                    # Refresh the task when the path changes (fails silently without privileges; enabled state is preserved)
                    try:
                        _no_window_proc(["schtasks", "/Create", "/TN", AUTOSTART_TASK, "/TR", cmd,
                                         "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"])
                    except Exception:
                        pass
        except Exception:
            pass

    def _toggle_autostart(self):
        if self.autostart_busy:
            return
        target = not self.autostart_on
        self.autostart_busy = True
        self._auto_hint("正在开启随 Windows 启动…" if target else "正在关闭随 Windows 启动…", MUTED)
        threading.Thread(target=self._autostart_worker, args=(target,), daemon=True,
                         name="pcmon-autostart-set").start()

    def _autostart_worker(self, target):
        try:
            ok, info = set_autostart(target)
        except Exception as e:  # noqa: BLE001
            ok, info = False, str(e)
        self._post({"autostart_result": True, "ok": ok, "on": target, "info": info})

    def _auto_apply(self, evt):
        if evt.get("autostart_state"):
            self.autostart_on = bool(evt.get("on"))
            self.autostart_method = evt.get("method") or ""
            self._draw_switch()
            if self.autostart_on:
                if self.autostart_method == "task":
                    self._auto_hint("已开启 · 登录后以最高权限后台启动，不弹 UAC 提示。", GREEN)
                else:
                    self._auto_hint("已开启 · 登录后自动后台启动（当前用户权限）。", GREEN)
            else:
                self._auto_hint("已关闭 · 登录 Windows 后不会自动启动。", DIM)
            return
        # Switch result
        self.autostart_busy = False
        ok = bool(evt.get("ok"))
        target = bool(evt.get("on"))
        info = evt.get("info") or ""
        if ok:
            self.autostart_on = target
            self.autostart_method = info if target else ""
            self._draw_switch()
            if target:
                if info == "task":
                    self._auto_hint("已开启 · 登录后以最高权限后台启动，不弹 UAC 提示。", GREEN)
                    self._tray(notify=("已开启随 Windows 启动。\n下次登录后会自动在托盘后台运行。", APP_TITLE))
                else:
                    self._auto_hint("已开启 · 登录后自动后台启动（当前用户权限）。", GREEN)
                    self._tray(notify=("已开启随 Windows 启动。\n下次登录后会自动在后台运行。", APP_TITLE))
            else:
                self._auto_hint("已关闭 · 登录 Windows 后不会自动启动。", MUTED)
                self._tray(notify=("已关闭随 Windows 启动。", APP_TITLE))
        else:
            self._draw_switch()
            self._auto_hint("设置失败：" + (info or "未知错误"), RED)

    # ---- Tray
    def _build_tray_menu(self):
        import pystray
        cur = ui_i18n.get_lang()
        lang_menu = pystray.Menu(
            pystray.MenuItem("简体中文", lambda *a: self.q.put(("cmd", "lang:zh-CN")),
                             checked=lambda item: cur == "zh-CN", radio=True),
            pystray.MenuItem("繁體中文", lambda *a: self.q.put(("cmd", "lang:zh-Hant")),
                             checked=lambda item: cur == "zh-Hant", radio=True),
            pystray.MenuItem("English", lambda *a: self.q.put(("cmd", "lang:en")),
                             checked=lambda item: cur == "en", radio=True),
        )
        return pystray.Menu(
            pystray.MenuItem(tr("显示主窗口"), lambda *a: self.q.put(("cmd", "show")), default=True),
            pystray.MenuItem(tr("打开监控页面"), lambda *a: self.q.put(("cmd", "open"))),
            pystray.MenuItem(tr("复制局域网地址"), lambda *a: self.q.put(("cmd", "copy"))),
            pystray.MenuItem(tr("修改端口…"), lambda *a: self.q.put(("cmd", "port"))),
            pystray.MenuItem(tr("重新检测传感器"), lambda *a: self.q.put(("cmd", "retry"))),
            pystray.MenuItem(tr("导出诊断报告"), lambda *a: self.q.put(("cmd", "diag"))),
            pystray.MenuItem(tr("随 Windows 启动"), lambda *a: self.q.put(("cmd", "autostart")),
                             checked=lambda item: bool(self.autostart_on)),
            pystray.MenuItem(tr("语言"), lang_menu),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(tr("退出"), lambda *a: self.q.put(("cmd", "exit"))),
        )

    def _rebuild_tray(self):
        if self.icon is None:
            return
        try:
            import pystray
            self._tray_menu = self._build_tray_menu()
            self.icon.menu = self._tray_menu
            self.icon.update_menu()
        except Exception:
            pass

    def _init_tray(self):
        try:
            from PIL import Image
            import pystray
        except Exception:
            self.icon = None
            return
        try:
            img = Image.open(resource_path(os.path.join("assets", "pcmon.png")))
        except Exception:
            img = Image.new("RGBA", (64, 64), (23, 26, 33, 255))
        self._tray_img = img
        menu = self._build_tray_menu()
        self._tray_menu = menu
        self.icon = pystray.Icon("pcmon", img, tr(APP_TITLE) + " · " + tr("服务启动中"), menu)
        threading.Thread(target=self.icon.run, daemon=True, name="pcmon-tray").start()

    def _tray(self, title=None, notify=None):
        icon = self.icon
        if icon is None:
            return
        try:
            if title:
                icon.title = tr(title)
            if notify:
                icon.notify(tr(notify[0]), tr(notify[1]))
        except Exception:
            pass

    # ---- Events
    def _start_show_watcher(self):
        """Watch the Show Main Window named event, triggered by a second process on duplicate launch."""
        try:
            k = _kernel32()
            self._show_ev = k.CreateEventW(None, False, False, SHOW_EVENT)
            if not self._show_ev:
                return
        except Exception:
            self._show_ev = None
            return

        def watch():
            try:
                while True:
                    rc = _kernel32().WaitForSingleObject(self._show_ev, 400)
                    if rc == 0:
                        self.q.put(("cmd", "show"))
            except Exception:
                pass

        threading.Thread(target=watch, daemon=True, name="pcmon-show").start()

    def _bind(self):
        self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
        self.root.bind("<Unmap>", self._on_unmap)

    def _on_unmap(self, ev):
        try:
            if ev.widget is self.root and self.root.state() == "iconic":
                self.root.after(1, self._hide_to_tray)
        except Exception:
            pass

    def _hide_to_tray(self):
        if self.hidden:
            return
        self.hidden = True
        try:
            if self.hw_win is not None:
                self.hw_win.close()
        except Exception:
            self.hw_win = None
        try:
            self.root.withdraw()
        except Exception:
            pass
        if not self.hint_notified:
            self.hint_notified = True
            self._tray(notify=("PC 工况监控台仍在后台运行。\n右键托盘图标可重新打开窗口或退出。", APP_TITLE))

    def _show_window(self):
        self.hidden = False
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(250, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except Exception:
            pass

    def _show_hw(self):
        """Open (or bring to front) the Hardware Inventory panel."""
        hw = self.hw_win
        if hw is not None:
            try:
                hw.top.deiconify()
                hw.top.lift()
                hw.top.focus_force()
                hw.refresh()
                return
            except Exception:
                self.hw_win = None
        try:
            self.hw_win = HwWindow(self)
        except Exception:
            self.hw_win = None

    def _hw_after_retry(self, ok, text):
        hw = self.hw_win
        if hw is None:
            return
        try:
            hw.refresh()
            hw._msg(text, GREEN if ok else AMBER)
        except Exception:
            pass

    def _open_page(self):
        url = self.url_local or self.url_lan
        if url:
            try:
                webbrowser.open(url)
            except Exception:
                pass

    def _copy_url(self):
        url = self.url_lan or self.url_local
        if not url:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self.root.update()
        except Exception:
            pass
        self._tray(notify=("已复制局域网地址：\n" + url, APP_TITLE))

    # ---- State updates
    def _post(self, evt):
        self.q.put(("evt", evt))

    def _pump(self):
        try:
            while True:
                try:
                    kind, data = self.q.get_nowait()
                except queue.Empty:
                    break
                if kind == "evt":
                    self._apply(data)
                elif kind == "cmd":
                    self._do_cmd(data)
        except Exception:
            pass
        self.root.after(80, self._pump)

    def _do_cmd(self, cmd):
        if cmd == "open":
            self._open_page()
        elif cmd == "show":
            self._show_window()
        elif cmd == "copy":
            self._copy_url()
        elif cmd == "port":
            self._show_window()
            try:
                self.ent_port.focus_set()
                self.ent_port.select_range(0, "end")
            except Exception:
                pass
        elif cmd == "autostart":
            self._toggle_autostart()
        elif cmd == "retry":
            self._on_retry()
        elif cmd == "diag":
            self._export_diag()
        elif cmd == "exit":
            self._quit()
        elif isinstance(cmd, str) and cmd.startswith("lang:"):
            self._set_lang(cmd.split(":", 1)[1])

    def _apply(self, evt):
        if "port_result" in evt:
            self._port_done(evt)
            return
        if "autostart_state" in evt or "autostart_result" in evt:
            self._auto_apply(evt)
            return
        if "retry_result" in evt:
            self._retry_done(evt)
            return
        if "diag_result" in evt:
            self._diag_done(evt)
            return
        state = evt.get("state")
        if state in ("starting", None) and evt.get("detail") and not evt.get("final"):
            # Staged startup status text
            self.lbl_detail.configure(text=evt["detail"], fg=MUTED)
            return
        if state == "running":
            self.state = "running"
            lan = evt.get("lan") or []
            port = int(evt.get("port") or self.port or 188)
            self.port = port
            self.url_local = "http://127.0.0.1:%d/" % port
            self.url_lan = ("http://%s:%d/" % (lan[0], port)) if lan else self.url_local
            try:
                focused = self.root.focus_get()
            except Exception:
                focused = None
            if focused is not self.ent_port and not self.port_applying:
                self.var_port.set(str(port))
            if self.port_applying:
                self.port_applying = False
                self.btn_port.configure(state="normal")
                self._port_hint("已切换到端口 %d，新地址已生效并已记住" % port, GREEN)
            self.lbl_status.configure(text="监控运行中", fg=INK)
            self.lbl_lan.configure(text=self.url_lan, fg=ORANGE)
            self.lbl_local.configure(text=self.url_local, fg=TEXT)
            self.btn_open.configure(state="normal", bg=ORANGE)
            self.btn_copy.configure(state="normal")
            self.base_detail = evt.get("detail", "")
            self.started_at = time.time()
            self.lbl_detail.configure(text=self.base_detail + " · 已运行 00:00:00", fg=MUTED)
            sensors = evt.get("sensors") or []
            if sensors:
                all_ok = all(ok for _, ok, _ in sensors)
                parts = [("✓ " if ok else "— ") + name for name, ok, _ in sensors]
                self.lbl_sensors.configure(text="  ".join(parts), fg=GREEN if all_ok else AMBER)
            self._pawnio_ok = bool(evt.get("pawnOk", False))
            self._gpu_ok = bool(evt.get("gpuOk", False))
            self._pawnio_reason = evt.get("pawnReason")
            self._pawnio_error = evt.get("pawnError")
            self.retry_busy = False
            if not evt.get("fw", True):
                self.lbl_sensors.configure(text=(self.lbl_sensors.cget("text") + "   （防火墙规则未写入，其他设备可能无法访问）"), fg=AMBER)
            self._tray(title=APP_TITLE + " · 监控运行中",
                       notify=("监控运行中\n局域网访问：" + self.url_lan, APP_TITLE))
            self.root.after(40, lambda: self._fit_window(False))
            return
        if state == "error":
            self.state = "error"
            self.lbl_status.configure(text="启动失败", fg=RED)
            self.lbl_detail.configure(text=evt.get("detail", "未知错误"), fg="#ff9c9c")
            self.lbl_lan.configure(text="—", fg=DIM)
            self.lbl_local.configure(text="—", fg=DIM)
            self.btn_port.configure(state="normal")
            self.port_applying = False
            self._tray(title=APP_TITLE + " · 启动失败")
            self.root.after(40, lambda: self._fit_window(False))

    def _animate(self):
        try:
            if self.state == "starting":
                shades = ["#ff8c1a", "#e07a12", "#b8630f", "#e07a12", "#ffa64d", "#ffd08a", "#ffa64d", "#e07a12"]
                c = shades[self._dot_phase % len(shades)]
                self._dot_phase += 1
                self.dot.itemconfigure(self.dot_item, fill=c)
                self.dot.itemconfigure(self.dot_ring, outline="")
            elif self.state == "running":
                self.dot.itemconfigure(self.dot_item, fill=GREEN)
                self.dot.itemconfigure(self.dot_ring, outline="#1f4a31")
                if self.started_at is not None and not self.hidden:
                    self.lbl_detail.configure(text=self.base_detail + " · 已运行 " + hms(time.time() - self.started_at))
            else:
                self.dot.itemconfigure(self.dot_item, fill=RED)
                self.dot.itemconfigure(self.dot_ring, outline="#4a1f1f")
        except Exception:
            pass
        try:
            self._i18n.refresh(self.root)
            if self.hw_win is not None and self.hw_win.top.winfo_exists():
                self._i18n.refresh(self.hw_win.top)
        except Exception:
            pass
        self.root.after(140 if self.state == "starting" else 500, self._animate)

    def _update_live(self):
        """Refresh the CPU current frequency in the main window every second."""
        try:
            col = getattr(self.sv, "COLLECTOR", None) if self.sv is not None else None
            snap = col.get() if col is not None else None
            if snap:
                c = snap.get("cpu") or {}
                if c.get("freqMhz") is not None:
                    txt = "CPU 当前频率 %d MHz" % int(round(c["freqMhz"]))
                else:
                    txt = "CPU 当前频率 —"
                self.lbl_live.configure(text=txt)
        except Exception:
            pass
        try:
            self.root.after(1000, self._update_live)
        except Exception:
            pass

    # ---- Startup flow
    def _start_worker(self):
        threading.Thread(target=self._worker, daemon=True, name="pcmon-startup").start()

    # ---- Port settings
    def _port_hint(self, text, color=DIM):
        try:
            self.lbl_port.configure(text=text, fg=color)
            self.root.after(20, lambda: self._fit_window(False))
        except Exception:
            pass

    def _apply_port(self):
        if self.port_applying:
            return
        raw = (self.var_port.get() or "").strip()
        sv = self.sv
        if sv is None:
            self._port_hint("服务模块未就绪，无法修改端口", RED)
            return
        if not raw.isdigit():
            self._port_hint("请输入 1–65535 之间的数字端口号", RED)
            return
        new_port = int(raw)
        if not (sv.PORT_MIN <= new_port <= sv.PORT_MAX):
            self._port_hint("端口范围应为 %d–%d" % (sv.PORT_MIN, sv.PORT_MAX), RED)
            return
        if self.state == "starting":
            return
        if self.state == "running" and new_port == self.port and self.httpd is not None:
            self._port_hint("当前已在端口 %d 上运行，无需修改" % new_port, MUTED)
            return
        self.port_applying = True
        self.btn_port.configure(state="disabled")
        if self.state == "error":
            # Startup failed (usually port in use): rerun the startup flow after changing the port
            sv.PORT = new_port
            sv.save_config({"port": new_port})
            self.port = new_port
            self.state = "starting"
            self.lbl_status.configure(text="服务启动中…", fg=INK)
            self.lbl_detail.configure(text="正在使用端口 %d 重新启动服务…" % new_port, fg=MUTED)
            self.lbl_lan.configure(text="等待服务启动…", fg=DIM)
            self.lbl_local.configure(text="—", fg=DIM)
            self.btn_open.configure(state="disabled", bg="#3a2a15")
            self.btn_copy.configure(state="disabled")
            self._tray(title=APP_TITLE + " · 服务启动中")
            self._port_hint("正在切换到端口 %d …" % new_port, MUTED)
            self._start_worker()
            return
        self._port_hint("正在切换到端口 %d …" % new_port, MUTED)
        threading.Thread(target=self._change_port, args=(new_port,), daemon=True, name="pcmon-port").start()

    def _change_port(self, new_port):
        """Hot-switch port at runtime: bind the new port first, then close the old one; failure leaves the original service untouched."""
        sv = self.sv
        try:
            httpd, fail = sv._bind_server(new_port, take_over=False)
            if httpd is None:
                err, probe = fail or (None, None)
                if probe:
                    msg = "端口 %d 上已有另一个监控服务在运行，请换一个端口" % new_port
                else:
                    msg = "端口 %d 被其他程序占用或不可用（%s）" % (new_port, err)
                self._post({"port_result": "fail", "port": new_port, "error": msg})
                return
            httpd.daemon_threads = True
            threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5},
                             daemon=True, name="pcmon-http").start()
            old = self.httpd
            self.httpd = httpd
            sv.PORT = new_port
            sv.save_config({"port": new_port})
            if old is not None and old is not httpd:
                try:
                    old.shutdown()
                    old.server_close()
                except Exception:
                    pass
            self._post({"port_result": "ok", "port": new_port})
        except Exception:
            self._post({"port_result": "fail", "port": new_port,
                        "error": "切换异常：" + traceback.format_exc(limit=2)})

    def _port_done(self, evt):
        self.port_applying = False
        self.btn_port.configure(state="normal")
        if evt.get("port_result") == "ok":
            self.port = int(evt["port"])
            lan = self.sv.lan_addresses() if self.sv is not None else []
            self.url_local = "http://127.0.0.1:%d/" % self.port
            self.url_lan = ("http://%s:%d/" % (lan[0], self.port)) if lan else self.url_local
            self.lbl_lan.configure(text=self.url_lan, fg=ORANGE)
            self.lbl_local.configure(text=self.url_local, fg=TEXT)
            self.btn_open.configure(state="normal", bg=ORANGE)
            self.btn_copy.configure(state="normal")
            self.var_port.set(str(self.port))
            self._tray(title=APP_TITLE + " · 监控运行中",
                       notify=("服务端口已切换为 %d\n局域网访问：%s" % (self.port, self.url_lan), APP_TITLE))
            self._port_hint("已切换到端口 %d，新地址已生效并已记住" % self.port, GREEN)
        else:
            self._port_hint("切换失败：%s" % evt.get("error", "未知错误"), RED)

    def _worker(self):
        try:
            self._post({"state": "starting", "detail": "正在准备运行环境…"})
            import server as sv
            self.sv = sv
            self._post({"state": "starting", "detail": "正在配置防火墙入站规则…"})
            fw = sv.ensure_firewall()
            self._post({"state": "starting", "detail": "正在连接硬件传感器（NVML · ADL · PDH）…"})
            if not sv.COLLECTOR.is_alive():
                sv.COLLECTOR.start()
            t0 = time.time()
            while time.time() - t0 < 8.0 and sv.COLLECTOR.get() is None:
                time.sleep(0.1)
            self._post({"state": "starting", "detail": "正在启动局域网服务…"})
            httpd, fail = sv._bind_server()
            if httpd is None:
                err, h = fail
                if h:
                    # Another instance of this monitor already holds the port (e.g. old CLI instance that cannot be taken over)
                    col = h.get("collector") or {}
                    pinfo = col.get("pawnio") or {}
                    pawn = bool(pinfo.get("ok"))
                    gpu = bool((col.get("gpu") or col.get("adl") or {}).get("ok"))
                    pdh = bool((col.get("pdh") or {}).get("ok"))
                    detail = "检测到同款监控服务已在运行，已直接复用现有实例。"
                    if not pawn:
                        detail = "检测到同款监控服务已在运行（%s，CPU 温度 / 封装功耗不可读）。" % sv.describe_pawnio_reason(pinfo.get("reason"))
                    self._post({"state": "running", "existing": True, "lan": sv.lan_addresses(), "port": sv.PORT,
                                "fw": True, "detail": detail,
                                "pawnOk": pawn, "gpuOk": gpu, "pawnReason": pinfo.get("reason"),
                                "pawnError": pinfo.get("error"),
                                "sensors": [("CPU 温度", pawn, 1), ("封装功耗", pawn, 1),
                                            ("GPU", gpu, 1), ("内存·磁盘", pdh, 1), ("网速·带宽", pdh, 1)]})
                    return
                self._post({"state": "error", "detail": "端口 %d 被其他程序占用（%s）。可在下方「服务端口」改填其他端口后点「保存并切换」重试。" % (sv.PORT, err)})
                return
            self.httpd = httpd
            threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5},
                             daemon=True, name="pcmon-http").start()
            info = sv.COLLECTOR.info()
            pinfo = info["pawnio"]
            pawn = bool(pinfo["ok"])
            gpu = bool(info["gpu"]["ok"])
            pdh = bool(info["pdh"]["ok"])
            if pawn:
                detail = "硬件直读已就绪，数据每秒刷新"
            else:
                detail = "硬件直读已就绪（%s，CPU 温度 / 封装功耗不可用），数据每秒刷新" % sv.describe_pawnio_reason(pinfo.get("reason"))
            self._post({
                "state": "running", "lan": sv.lan_addresses(), "port": sv.PORT, "fw": fw,
                "detail": detail,
                "pawnOk": pawn, "gpuOk": gpu, "pawnReason": pinfo.get("reason"), "pawnError": pinfo.get("error"),
                "sensors": [("CPU 温度", pawn, 1), ("封装功耗", pawn, 1), ("GPU", gpu, 1),
                            ("内存·磁盘", pdh, 1), ("网速·带宽", pdh, 1)],
            })
        except Exception:
            self._post({"state": "error", "detail": "启动异常：" + traceback.format_exc(limit=3)})

    def _quit(self):
        try:
            self._tray(title=APP_TITLE)
        except Exception:
            pass
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        try:
            if self.httpd is not None:
                self.httpd.shutdown()
                self.httpd.server_close()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        try:
            self.root.mainloop()
        finally:
            os._exit(0)


def main():
    try:
        try:
            ui_i18n.set_lang(ui_i18n.load_saved_lang())
        except Exception:
            pass
        if not acquire_single_instance():
            if "--autostart" in sys.argv:
                # Auto-start at logon with an instance already running: exit silently
                return
            # An instance is running: restore its main window and show the Already Running notice
            signal_existing_instance()
            info = probe_service()
            AlreadyRunningWindow(info).run()
            return
        MonitorApp().run()
    except Exception:
        # Last-resort fallback when no window can start: write a log and show a system message
        try:
            log = os.path.join(os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)), "pc-monitor-error.log")
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + traceback.format_exc() + "\n")
        except Exception:
            pass
        try:
            ctypes.windll.user32.MessageBoxW(0, "监控程序启动失败，详情见同目录 pc-monitor-error.log", APP_TITLE, 0x10)
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
