# -*- coding: utf-8 -*-
"""UI translation helpers for the desktop shell (zh-CN source, zh-Hant / en runtime)."""
import ctypes
import json
import os
import re
import sys
from ctypes import wintypes

_BASE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
LANGUAGES = (
    ("zh-CN", "简体中文"),
    ("zh-Hant", "繁體中文"),
    ("en", "English"),
)
LANGUAGE_CODES = tuple(code for code, _ in LANGUAGES)
_LANG = "zh-CN"
_DATA = None
_EN_RE = None
_HANT_RE = None
_EN = None
_HANT = None
_HANT_CHARS = None
_HAS_HAN = re.compile(r"[\u4e00-\u9fff]")
_HAN_CH = re.compile(r"[\u4e00-\u9fff]")


def _load():
    global _DATA, _EN_RE, _HANT_RE, _EN, _HANT, _HANT_CHARS
    if _DATA is not None:
        return
    try:
        with open(os.path.join(_BASE, "i18n.json"), "r", encoding="utf-8") as fh:
            _DATA = json.load(fh)
    except Exception:
        _DATA = {"en": {}, "hant": {}, "hant_chars": {}}
    _EN = _DATA.get("en") or {}
    _HANT = _DATA.get("hant") or {}
    _HANT_CHARS = _DATA.get("hant_chars") or {}

    def make_re(keys):
        keys = sorted(keys, key=len, reverse=True)
        if not keys:
            return None
        return re.compile("|".join(re.escape(k) for k in keys))

    _EN_RE = make_re(_EN.keys())
    _HANT_RE = make_re(_HANT.keys())


def get_lang():
    return _LANG


def set_lang(lang):
    global _LANG
    if lang not in LANGUAGE_CODES:
        lang = "zh-CN"
    _LANG = lang
    return _LANG


def normalize_lang(lang):
    subtags = str(lang or "").lower().replace("_", "-").split("-")
    if subtags[0] == "en":
        return "en"
    if subtags[0] == "zh":
        if "hans" in subtags[1:]:
            return "zh-CN"
        if any(tag in ("hant", "tw", "hk", "mo") for tag in subtags[1:]):
            return "zh-Hant"
    return "zh-CN"


def windows_display_language():
    """Map the first language in the current Windows user's display language list."""
    if sys.platform != "win32":
        return "zh-CN"
    try:
        get_languages = ctypes.WinDLL("kernel32").GetUserPreferredUILanguages
        get_languages.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.ULONG),
                                  wintypes.LPWSTR, ctypes.POINTER(wintypes.ULONG))
        get_languages.restype = wintypes.BOOL
        mui_language_name = 0x8
        count = wintypes.ULONG()
        size = wintypes.ULONG()
        if get_languages(mui_language_name, ctypes.byref(count), None, ctypes.byref(size)) and size.value:
            buffer = ctypes.create_unicode_buffer(size.value)
            if get_languages(mui_language_name, ctypes.byref(count), buffer, ctypes.byref(size)):
                return normalize_lang(buffer.value)
    except (AttributeError, OSError):
        pass
    return "zh-CN"


def tr(text, lang=None):
    """Translate a Chinese source string into the active (or given) language."""
    _load()
    target = lang or _LANG
    if not text or target == "zh-CN" or not _HAS_HAN.search(str(text)):
        return text
    s = str(text)
    if target == "en":
        if _EN_RE is None:
            return s
        out = _EN_RE.sub(lambda m: _EN.get(m.group(0), m.group(0)), s)
        for a, b in (("：", ": "), ("。", ". "), ("，", ", "), ("、", ", "),
                     ("（", " ("), ("）", ") "), ("！", "! "), ("？", "? ")):
            out = out.replace(a, b)
        out = re.sub(r"[ \t]{2,}", " ", out)
        return out.strip() if s.strip() and not s.endswith(" ") else out
    out = _HANT_RE.sub(lambda m: _HANT.get(m.group(0), m.group(0)), s) if _HANT_RE else s
    return _HAN_CH.sub(lambda m: _HANT_CHARS.get(m.group(0), m.group(0)), out)


class WidgetTranslator:
    """Translate Tk widget text/title options in place and keep originals across switches."""

    def __init__(self):
        self._rec = {}  # widget -> (source, shown)

    def _map(self, key, current):
        rec = self._rec.get(key)
        if rec is None or current != rec[1]:
            source = current
        else:
            source = rec[0]
        target = tr(source)
        self._rec[key] = (source, target)
        return target

    def refresh(self, root):
        if root is None:
            return
        try:
            self._walk(root)
        except Exception:
            pass

    def _walk(self, w):
        try:
            if w.winfo_exists() == 0:
                return
        except Exception:
            return
        try:
            cur = w.cget("text")
        except Exception:
            cur = None
        if isinstance(cur, str) and cur:
            try:
                target = self._map(w, cur)
                if target != cur:
                    w.configure(text=target)
            except Exception:
                pass
        try:
            t = w.title()
        except Exception:
            t = None
        if isinstance(t, str) and t:
            try:
                target = self._map((w, "title"), t)
                if target != t:
                    w.title(target)
            except Exception:
                pass
        try:
            for child in w.winfo_children():
                self._walk(child)
        except Exception:
            pass
