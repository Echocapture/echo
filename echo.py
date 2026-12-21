# Echo - free game capture for Windows. https://github.com/Echocapture/echo
# Copyright (C) 2026 Echocapture and contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# This program is free software: you can redistribute it and/or modify it under the terms of
# the GNU General Public License as published by the Free Software Foundation, either version 3
# of the License, or (at your option) any later version. It comes WITHOUT ANY WARRANTY; see the
# LICENSE file for details.

"""Echo - a console-style "Create" menu for Windows PCs.

Keeps the last few minutes of your screen and system audio in a rolling buffer
(GPU capture and encoding through ffmpeg). Press the hotkey and a menu slides up
from the bottom of the screen: take a screenshot, save recent gameplay
(15 seconds up to 30 minutes), or start and stop a recording.
"""

import os

# numpy's math library reserves a large memory block per CPU thread (755 MB on a
# 32-thread CPU). We only use numpy to convert audio samples, so one thread is plenty.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

import ctypes
import datetime
import json
import logging
import math
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import types
import uuid
import warnings
from ctypes import wintypes
from pathlib import Path

import tkinter as tk
from tkinter import messagebox

APP = "Echo"
APP_TITLE = "Echo"
APP_VERSION = "Beta V56"   # V + how many times the build has been updated (+1 per new build)
FROZEN = getattr(sys, "frozen", False)  # True when running as the installed Echo.exe
HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP
DATA.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA / "config.json"
BUFFER_ROOT = DATA / "buffer"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
DEBUG_VISIBLE = os.environ.get("ECHO_VISIBLE_IN_CAPTURE") == "1"

logging.basicConfig(
    filename=DATA / "log.txt",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(APP)
warnings.filterwarnings("ignore", module="soundcard")

DEFAULTS = {
    "menu_hotkey": "ctrl+alt+c",
    "screenshot_hotkey": "",
    "quick_clip_hotkey": "",
    "quick_clip_seconds": 60,
    "clip_lengths_seconds": [15, 30, 60, 120, 300, 900],
    "buffer_minutes": 15,
    "monitor": 0,
    "fps": 60,
    "quality": 23,
    "max_bitrate_mbps": 50,
    "resolution": 0,          # 0 = the screen's own size; else the height to record at (1080 = 1080p)
    "record_audio": True,
    "record_friends": False,
    "record_mic": False,
    "mic_volume": 1.0,
    "mic_device": "",
    "preview_volume": 0.8,
    "encoder": "auto",
    "save_folder": "",
    "per_game_folders": True,
    "check_updates": True,
    "menu_style": "classic",   # how the menu looks: a key of THEMES
    "capture_mode": "always",  # "always", or "games": keep recent gameplay only while a game is in front
    "game_apps": [],           # apps (.exe names) the user said are games
    "not_game_apps": [],       # ... and ones they said are not
    "ffmpeg": "ffmpeg",
}

# ----------------------------------------------------------------------------
# Win32 helpers
# ----------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.SetFocus.argtypes = [wintypes.HWND]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.OpenEventW.restype = wintypes.HANDLE
kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.SetEvent.argtypes = [wintypes.HANDLE]
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
# Opening Echo while it already runs signals this event; the running Echo then shows a notice
ALREADY_RUNNING_EVENT = "Local\\EchoOpenedAgain"
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]


def set_dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


# Echo's menu windows can be seen by Discord and other screen-sharing apps (Windows can't show
# them to Discord yet hide them from Echo's recorder, so saves end before the menu opens).
# Notices and other helper windows stay hidden from capture.
SHOW_IN_SHARES = True


def exclude_from_capture(hwnd, shareable=False):
    """Hide our own windows from screen capture, so menus never end up in clips.
    Menu windows (`shareable`) stay visible to screen shares."""
    if DEBUG_VISIBLE:
        return
    try:
        visible = shareable and SHOW_IN_SHARES
        user32.SetWindowDisplayAffinity(hwnd, 0 if visible else 0x11)  # 0x11 = WDA_EXCLUDEFROMCAPTURE
    except Exception:
        pass


class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16), ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]

    def __init__(self, text):
        super().__init__()
        ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(self))


def _com_call(obj, index, *args, argtypes=()):
    """Call method number `index` of a COM object (a raw interface pointer)."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(obj, *args) & 0xFFFFFFFF


def choose_folder(owner, title, start=None):
    """Windows' folder picker. Blocks, so run it on its own thread: it sets up COM the way the
    picker needs (single-threaded), whatever the app's main thread did. (Tk's own picker hung
    for good once the sound library had set up the main thread's COM the other way.)
    Returns the chosen path, or None if cancelled."""
    ole32 = ctypes.windll.ole32
    hr = ole32.CoInitializeEx(None, 0x2 | 0x4) & 0xFFFFFFFF  # COINIT_APARTMENTTHREADED | DISABLE_OLE1DDE
    dlg = ctypes.c_void_p()
    try:
        if ole32.CoCreateInstance(ctypes.byref(_GUID("{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}")), None, 1,
                                  ctypes.byref(_GUID("{D57C7288-D4AD-4768-BE02-9D969532D960}")),
                                  ctypes.byref(dlg)) & 0xFFFFFFFF:
            raise OSError("the folder picker isn't available")
        opts = ctypes.c_uint32()
        _com_call(dlg, 10, ctypes.byref(opts), argtypes=(ctypes.c_void_p,))          # GetOptions
        _com_call(dlg, 9, opts.value | 0x20 | 0x40, argtypes=(ctypes.c_uint32,))    # PICKFOLDERS, FILESYSTEM
        _com_call(dlg, 17, title, argtypes=(ctypes.c_wchar_p,))                      # SetTitle
        if start and os.path.isdir(start):
            item = ctypes.c_void_p()
            if not ctypes.windll.shell32.SHCreateItemFromParsingName(
                    ctypes.c_wchar_p(str(start)), None,
                    ctypes.byref(_GUID("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")), ctypes.byref(item)):
                _com_call(dlg, 12, item, argtypes=(ctypes.c_void_p,))                # SetFolder
                _com_call(item, 2)
        if _com_call(dlg, 3, owner, argtypes=(wintypes.HWND,)):                      # Show: cancelled
            return None
        item = ctypes.c_void_p()
        if _com_call(dlg, 20, ctypes.byref(item), argtypes=(ctypes.c_void_p,)):      # GetResult
            return None
        name = ctypes.c_wchar_p()
        try:
            if _com_call(item, 5, 0x80058000, ctypes.byref(name),                    # GetDisplayName
                         argtypes=(ctypes.c_uint32, ctypes.c_void_p)):
                return None
            path = name.value
            ole32.CoTaskMemFree(name)
            return path
        finally:
            _com_call(item, 2)
    finally:
        if dlg:
            _com_call(dlg, 2)
        if hr in (0, 1):
            ole32.CoUninitialize()


def set_owner(hwnd, owner):
    """Make `hwnd` belong to `owner`: Windows then always keeps it in front of its owner,
    in the same instant the owner moves to the front (so nothing flickers)."""
    user32.SetWindowLongPtrW(hwnd, -8, owner)  # GWLP_HWNDPARENT


def raise_above(hwnd):
    """Bring a window to the very front of the always-on-top windows without activating it."""
    user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)


class SystemHotkeys:
    """Shortcuts registered with Windows itself (RegisterHotKey). Unlike a keyboard hook they
    keep working while a game keeps the PC busy (Windows quietly removes a hook that answers
    slowly) and while the game in front runs as administrator."""
    MODS = {"ctrl": 2, "left ctrl": 2, "right ctrl": 2, "control": 2, "alt": 1, "left alt": 1,
            "right alt": 1, "shift": 4, "left shift": 4, "right shift": 4,
            "windows": 8, "left windows": 8, "right windows": 8}
    NAMED = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "backspace": 0x08, "insert": 0x2D,
             "delete": 0x2E, "home": 0x24, "end": 0x23, "page up": 0x21, "page down": 0x22,
             "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "print screen": 0x2C,
             "pause": 0x13, "scroll lock": 0x91}

    def __init__(self):
        self._thread = self._tid = None

    @classmethod
    def parse(cls, hk):
        """'ctrl+alt+c' -> (modifier flags, virtual key), or None if Windows can't take it."""
        parts = [p.strip() for p in str(hk).lower().split("+")]
        mods = 0x4000                                   # MOD_NOREPEAT: holding the keys fires once
        for p_ in parts[:-1]:
            if p_ not in cls.MODS:
                return None
            mods |= cls.MODS[p_]
        k = parts[-1]
        if k in cls.MODS or not k:
            return None
        vk = cls.NAMED.get(k)
        m = re.fullmatch(r"f(\d{1,2})", k)
        if m and 1 <= int(m.group(1)) <= 24:
            vk = 0x6F + int(m.group(1))
        elif vk is None and len(k) == 1:
            r = user32.VkKeyScanW(k)
            if r == -1 or (r >> 8) & 0xFF:              # not on this keyboard, or needs Shift itself
                return None
            vk = r & 0xFF
        return (mods, vk) if vk else None

    def start(self, wanted):
        """Register [(keys, fn), ...] (dropping the ones from before); returns the keys that
        Windows refused (unknown here, or already taken by another app)."""
        self.stop()
        ready, failed, done = threading.Event(), [], []

        def run():
            self._tid = kernel32.GetCurrentThreadId()
            ids = {}
            for n, (hk, fn) in enumerate(wanted, 1):
                try:
                    spec = self.parse(hk)
                    ok = bool(spec) and bool(user32.RegisterHotKey(None, n, spec[0], spec[1]))
                except Exception:
                    log.exception("couldn't register shortcut %r", hk)
                    ok = False
                if ok:
                    ids[n] = fn
                    done.append(hk)
                else:
                    failed.append(hk)
            ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312 and msg.wParam in ids:      # WM_HOTKEY
                    try:
                        ids[msg.wParam]()
                    except Exception:
                        log.exception("shortcut failed")
            for n in ids:
                user32.UnregisterHotKey(None, n)

        self._thread = threading.Thread(target=run, daemon=True, name="hotkeys")
        self._thread.start()
        ready.wait(3)
        # anything not confirmed registered (even if the thread never got that far) is refused
        return [hk for hk, _ in wanted if hk not in done]

    def stop(self):
        if self._thread is not None and self._tid:
            user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)     # WM_QUIT
            self._thread.join(2)
        self._thread = self._tid = None


user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short


def force_foreground(hwnd):
    fg = user32.GetForegroundWindow()
    cur = kernel32.GetCurrentThreadId()
    other = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    if other and other != cur:
        user32.AttachThreadInput(other, cur, True)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    user32.SetFocus(hwnd)
    if other and other != cur:
        user32.AttachThreadInput(other, cur, False)
    if user32.GetForegroundWindow() != hwnd:
        # Windows blocks background apps from taking focus; any synthetic key press lifts
        # that lock. 0xE8 is an unassigned key, so no app reacts to it (an Alt tap would
        # put the previous app into menu-bar mode and steal focus back).
        user32.keybd_event(0xE8, 0, 0, 0)
        user32.keybd_event(0xE8, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
        log.info("focus fallback used, foreground ok: %s", user32.GetForegroundWindow() == hwnd)


DESKTOP_EXES = {"", "explorer", "shellexperiencehost", "searchhost", "startmenuexperiencehost",
                "applicationframehost", "pythonw", "python", "echo", "textinputhost", "lockapp"}
GENERIC_NAMES = {"game", "application", "launcher", "client", "main", "app", "unity", "unityplayer",
                 "unity player", "unrealgame", "unreal engine", "win64", "x64", "player", "start"}


def exe_info(path):
    """FileDescription / ProductName from an .exe's version info (what Task Manager shows)."""
    ver = ctypes.windll.version
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                   ctypes.POINTER(wintypes.UINT)]
    out = {}
    size = ver.GetFileVersionInfoSizeW(path, None)
    if not size:
        return out
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(path, 0, size, buf):
        return out
    p, n = ctypes.c_void_p(), wintypes.UINT()
    langs = []
    if ver.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(p), ctypes.byref(n)) and n.value >= 4:
        arr = (ctypes.c_ushort * (n.value // 2)).from_address(p.value)
        langs = [(arr[i], arr[i + 1]) for i in range(0, len(arr) - 1, 2)]
    for lang, cp in langs + [(0x0409, 0x04B0), (0x0409, 0x04E4), (0x0000, 0x04B0)]:
        for key in ("FileDescription", "ProductName"):
            if key not in out:
                q = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{key}"
                if ver.VerQueryValueW(buf, q, ctypes.byref(p), ctypes.byref(n)) and n.value:
                    out[key] = ctypes.wstring_at(p.value, n.value).rstrip("\0").strip()
    return out


def clean_name(text):
    """Make a name safe and tidy for a folder or file name."""
    text = re.sub(r"[™®©]", "", text or "")       # (TM) (R) (C)
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    text = text[:60].strip(" .")
    # names Windows keeps for devices can't be folders ("CON", "NUL", "COM1"...)
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])", text):
        text += " (app)"
    return text


def _from_exe_name(stem):
    stem = re.sub(r"(?i)[-_ ]?(win64|win32|x64|x86)?[-_ ]?shipping$", "", stem)
    stem = re.sub(r"(?i)[-_ ](win64|win32|x64|x86|dx11|dx12|vulkan)$", "", stem)
    stem = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=\d)", " ", stem)  # CamelCase -> Camel Case
    return clean_name(stem.replace("_", " "))


def foreground_app_name(hwnd):
    """The name of the game or app in front, as people would write it ("FINAL FANTASY XVI",
    not "ffxvi"). Used for the per-game folder and the file name."""
    path = ""
    try:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
        if h:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                path = buf.value
            kernel32.CloseHandle(h)
    except Exception:
        pass
    title = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, title, 256)
    return name_from(path, title.value)


def name_from(path, window_title=""):
    """Pick the best name for an app from its .exe and window title."""
    stem = Path(path).stem
    if stem.lower() in DESKTOP_EXES:
        return "Desktop"
    usable = lambda t: t and t.lower() not in GENERIC_NAMES and not re.search(
        r"(?i)bootstrap|shipping|launcher|crash|helper|\.exe$", t)
    try:
        info = exe_info(path) if path else {}
    except Exception:
        info = {}
    for cand in (info.get("FileDescription"), info.get("ProductName")):
        c = clean_name(cand)
        if usable(c):
            return c
    t = clean_name(window_title)
    if usable(t) and len(t) <= 50:
        return t
    return _from_exe_name(stem) or "Desktop"


# Apps that are never games, even full screen (browsers, video players, chat, launchers, tools)
NOT_GAMES = DESKTOP_EXES | {
    "brave", "chrome", "msedge", "firefox", "opera", "opera_gx", "vivaldi", "arc", "iexplore", "waterfox", "librewolf",
    "vlc", "mpc-hc64", "mpc-hc", "mpc-be64", "mpv", "potplayermini64", "potplayermini", "wmplayer", "video.ui",
    "microsoft.media.player", "netflix", "plex", "kodi", "stremio", "spotify", "itunes", "applemusic",
    "discord", "discordptb", "discordcanary", "slack", "teams", "ms-teams", "zoom", "whatsapp", "telegram",
    "obs64", "obs32", "streamlabs obs", "nvidia app", "nvidia overlay", "nvcontainer",
    "steam", "steamwebhelper", "epicgameslauncher", "eadesktop", "origin", "battle.net", "upc", "ubisoftconnect",
    "galaxyclient", "xboxpcapp", "gamebar", "riotclientservices", "riotclientux", "playnite.desktopapp",
    "code", "devenv", "notepad", "notepad++", "winword", "excel", "powerpnt", "outlook", "acrobat", "photoshop",
    "afterfx", "premiere pro", "resolve", "blender", "taskmgr", "mmc", "cmd", "powershell", "windowsterminal",
    "wt", "conhost", "claude", "chatgpt", "systemsettings", "snippingtool", "photos", "mspaint"}
# Folders games are installed in by the big stores
GAME_FOLDERS = ("\\steamapps\\common\\", "\\epic games\\", "\\xboxgames\\", "\\ea games\\",
                "\\ubisoft game launcher\\games\\", "\\gog games\\", "\\gog galaxy\\games\\",
                "\\riot games\\", "\\rockstar games\\", "\\battlestate games\\")


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.IsIconic.argtypes = [wintypes.HWND]


def window_exe(hwnd):
    """(process id, full .exe path) of a window."""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    path = ""
    h = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if h:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            path = buf.value
        kernel32.CloseHandle(h)
    return pid.value, path


def process_alive(pid):
    h = kernel32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if not h:   # access denied (a protected game): it's there. Anything else: it's gone.
        return ctypes.get_last_error() == 5
    try:
        return kernel32.WaitForSingleObject(h, 0) == 0x102   # WAIT_TIMEOUT: still running
    finally:
        kernel32.CloseHandle(h)


def covers_screen(hwnd):
    """True for full-screen and borderless-window games: no title bar, covering the whole screen
    (a maximised normal window stops at the taskbar and has a title bar)."""
    if not hwnd or user32.IsIconic(hwnd):
        return False
    r = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return False
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    if not user32.GetMonitorInfoW(wintypes.HMONITOR(user32.MonitorFromWindow(hwnd, 2)), ctypes.byref(mi)):
        return False
    m = mi.rcMonitor
    if not (r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom):
        return False
    return (user32.GetWindowLongW(hwnd, -16) & 0x00C00000) != 0x00C00000  # WS_CAPTION


def is_game(path, hwnd, cfg):
    if path.lower().endswith(".scr"):     # a screensaver is full screen, but not a game
        return False
    stem = Path(path).stem.lower()
    if stem in {a.lower() for a in cfg.get("game_apps", [])}:
        return True
    if stem in {a.lower() for a in cfg.get("not_game_apps", [])} or stem in NOT_GAMES:
        return False
    low = path.lower()
    return any(f in low for f in GAME_FOLDERS) or covers_screen(hwnd)


def _folder_key(name):
    return re.sub(r"[^0-9a-z]", "", name.lower())


def game_folder(base, name):
    """base\\<name>, reusing an existing folder for the same game even if it is written a little
    differently (NVIDIA writes "Black Myth: Wukong" as "Black Myth  Wukong")."""
    key = _folder_key(name)
    try:
        for entry in os.scandir(base):
            if entry.is_dir() and key and _folder_key(entry.name) == key:
                return Path(entry.path)
    except OSError:
        pass
    p = Path(base) / (clean_name(name) or "Desktop")
    p.mkdir(parents=True, exist_ok=True)
    return p


def screen_sizes():
    """Pixel size of each screen, main screen first (the order Echo's "Screen 1, 2..." uses)."""
    return [(w, h) for _, _, _, w, h in screens()]


def screens():
    """(handle, left, top, width, height) of each screen, main screen first."""
    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
    found = []
    Proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                              ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def cb(hmon, hdc, rect, data):
        mi = MONITORINFO(); mi.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            found.append((not (mi.dwFlags & 1), hmon, r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True
    try:
        user32.EnumDisplayMonitors(None, None, Proc(cb), 0)
    except Exception:
        pass
    found.sort(key=lambda m: m[0])   # the main screen first
    return [m[1:] for m in found]


# Windows 11's newer screen capture (Windows.Graphics.Capture): each picture comes with the moment it
# was shown, so Echo can keep exactly the right 60 a second (the older Desktop Duplication grabbed at
# slightly uneven moments: repeated and skipped pictures, judder). Colours are also right with HDR on,
# and turned screens come out upright. On Windows 10 it draws a yellow border, so there it isn't used.
NEW_CAPTURE = sys.getwindowsversion().build >= 22000


def as_graph(src, vargs, epoch=None):
    """Run a lavfi screen capture as a filter graph instead of an input: ffmpeg pauses reading an
    input that gets more than ~0.1 s ahead of the others, and the sound always arrives ~0.1 s
    late (it's mixed a little behind so it's complete), so the capture kept pausing and losing
    pictures (repeats and jumps in clips). A filter graph keeps capturing. With `epoch` (clock
    seconds) the pictures are timed by the clock from then, like the sound (see _run_session).
    Returns (input args, what to -map for the video, output args)."""
    if "lavfi" not in src:
        return src, "0:v", vargs
    i = src.index("lavfi")              # ... -f lavfi -i GRAPH
    graph, src = src[i + 2], src[:i - 1] + src[i + 3:]
    if epoch is not None:               # first picture: by the clock; the rest keep their spacing
        name, _, rest = graph.partition(",")
        graph = (f"{name},setpts='if(eq(N,0),st(9,RTCTIME/1000000-{epoch:.3f}-T));(T+ld(9))/TB'"
                 + ("," + rest if rest else ""))
    src = ["-filter_complex_threads" if a == "-filter_threads" else a for a in src]
    vargs = list(vargs)
    if "-vf" in vargs:                  # the encoder's own steps go on the end of the graph
        j = vargs.index("-vf")
        graph += "," + vargs[j + 1]
        del vargs[j:j + 2]
    return [*src, "-filter_complex", graph + "[v]"], "[v]", vargs


class Nudger:
    """A 1-pixel, almost invisible window on a screen, flickered only while the screen capture gets no
    pictures: it sends a picture only when something on the screen changes, so on a still screen
    (a paused game, a still desktop) the recording would stall. Hidden the rest of the time, so it
    never sits over a game."""

    def __init__(self, x, y):
        self.x, self.y = x, y
        self.on = False
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="nudge").start()

    def close(self):
        self._stop.set()

    def _run(self):
        u = user32
        u.CreateWindowExW.restype = wintypes.HWND
        u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                      wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, wintypes.BYTE, wintypes.DWORD]
        # layered | tool window | click-through | topmost | never activated; a plain popup
        hwnd = u.CreateWindowExW(0x80000 | 0x80 | 0x20 | 0x8 | 0x08000000, "Static", "", 0x80000000,
                                 self.x, self.y, 1, 1, None, None, None, None)
        if not hwnd:
            return
        msg, shown, a = wintypes.MSG(), False, 1
        try:
            while not self._stop.wait(0.05):
                while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):    # (stay responsive)
                    u.TranslateMessage(ctypes.byref(msg))
                    u.DispatchMessageW(ctypes.byref(msg))
                if self.on:
                    a = 3 - a      # 1/255 <-> 2/255: invisible, but the screen has changed
                    u.SetLayeredWindowAttributes(hwnd, 0, a, 2)
                    if not shown:
                        u.ShowWindow(hwnd, 4)      # SW_SHOWNOACTIVATE
                        shown = True
                elif shown:
                    u.ShowWindow(hwnd, 0)
                    shown = False
        finally:
            u.DestroyWindow(hwnd)


def resolution_name(w, h):
    """3840x2160 -> '4K', 2560x1440 -> '1440p', 1920x1080 -> '1080p' ..."""
    names = {4320: "8K", 2160: "4K", 1440: "1440p", 1080: "1080p", 720: "720p", 480: "480p"}
    if h in names and w >= h * 16 // 9 - 8:
        return names[h] if w <= h * 16 // 9 + 8 else f"{names[h]} ultrawide"
    return f"{w}×{h}"


RESOLUTIONS = (720, 1080, 1440, 2160)


def recording_size(cfg):
    """(width, height) Echo records at, and the screen's own size, for the chosen screen.
    Videos are shrunk only when a smaller resolution than the screen is chosen."""
    sizes = screen_sizes()
    i = int(cfg.get("monitor", 0))
    sw, sh = sizes[i] if 0 <= i < len(sizes) else (sizes[0] if sizes else (1920, 1080))
    want = int(cfg.get("resolution", 0) or 0)
    if not want or want >= sh:
        return (sw, sh), (sw, sh)
    w = int(round(sw * want / sh / 2)) * 2
    return (w, want), (sw, sh)


def bitrate_cap(cfg):
    """The quality's top bitrate, scaled down for smaller resolutions (fewer pixels need fewer bits)."""
    mb = int(cfg["max_bitrate_mbps"])
    (w, h), (sw, sh) = recording_size(cfg)
    return max(8, round(mb * (w * h) / (sw * sh))) if (w, h) != (sw, sh) else mb


def known_folder(guid):
    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]
    try:
        g = GUID.from_buffer_copy(uuid.UUID(guid).bytes_le)
        ptr = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(ptr)) == 0:
            path = ptr.value
            ctypes.windll.ole32.CoTaskMemFree(ptr)
            return Path(path)
    except Exception:
        pass
    return None


class _JobLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _JobExtLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JobLimits), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


_JOB = None


def kill_with_us(proc):
    """Put a child process in a job that Windows kills if this app exits or crashes,
    so a stray recorder can never keep filling the disk."""
    global _JOB
    try:
        if _JOB is None:
            job = kernel32.CreateJobObjectW(None, None)
            info = _JobExtLimits()
            info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            _JOB = job
        kernel32.AssignProcessToJobObject(_JOB, int(proc._handle))
    except Exception:
        log.exception("could not attach ffmpeg to job object")


# ----------------------------------------------------------------------------
# Config and small helpers
# ----------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            # utf-8-sig: Notepad and PowerShell may add an invisible BOM at the start
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            if "record_voice" in saved and "record_friends" not in saved:  # settings from Echo 1.2-1.4
                saved["record_friends"] = saved["record_mic"] = bool(saved["record_voice"])
            cfg.update(saved)
        except Exception:
            log.exception("bad config.json, using defaults")
    else:
        CONFIG_PATH.write_text(json.dumps(DEFAULTS, indent=2), encoding="utf-8")
    return clean_config(cfg)


ENCODERS = ("auto", "nvenc", "amf_direct", "amf", "qsv_direct", "qsv", "cpu", "gdi")


def clean_config(cfg):
    """A setting of the wrong kind (config.json edited by hand, damaged, or from another version)
    goes back to its default, one by one, so a single bad value can't stop Echo from starting."""
    def ok(k, v):
        d = DEFAULTS[k]
        if type(d) is bool:
            return type(v) is bool
        if type(d) in (int, float):
            if type(v) not in (int, float) or v != v or v < 0:      # (v != v: not a number)
                return False
            return k not in ("buffer_minutes", "fps", "quick_clip_seconds", "max_bitrate_mbps") or v > 0
        if type(d) is str:
            return isinstance(v, str)
        if k == "clip_lengths_seconds":
            return (isinstance(v, list) and v and
                    all(type(x) in (int, float) and not isinstance(x, bool) and x > 0 for x in v))
        return isinstance(v, list) and all(isinstance(x, str) for x in v)

    for k, d in DEFAULTS.items():
        v = cfg.get(k)
        if not ok(k, v):
            log.warning("setting %s = %r isn't valid, using %r", k, v, d)
            cfg[k] = list(d) if isinstance(d, list) else d
        elif type(d) is int and type(v) is float:
            cfg[k] = int(v)
    cfg["buffer_minutes"] = min(cfg["buffer_minutes"], 30)      # (there was a "Last hour" once)
    if cfg["capture_mode"] not in ("always", "games"):
        cfg["capture_mode"] = DEFAULTS["capture_mode"]
    if cfg["encoder"] not in ENCODERS:
        cfg["encoder"] = DEFAULTS["encoder"]
    if cfg["menu_style"] not in THEMES:     # a style from another version
        cfg["menu_style"] = DEFAULTS["menu_style"]
    if not cfg["ffmpeg"]:
        cfg["ffmpeg"] = DEFAULTS["ffmpeg"]
    return cfg


def save_config(cfg):
    keep = {k: cfg[k] for k in DEFAULTS if k in cfg}
    # written next to it, then swapped in: a crash or power cut mid-write can't leave half a file
    # (which used to reset every setting to the defaults on the next start)
    text = json.dumps(keep, indent=2)
    write_whole(CONFIG_PATH, lambda tmp: tmp.write_text(text, encoding="utf-8"))


# Save folders live in HKCU\Software\Echo so the installer and the app share them.
REG_KEY = r"Software\Echo"


def reg_get(name):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def reg_set(name, value):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, str(value))


def _folder(reg_name, known_guid, fallback, legacy=""):
    raw = reg_get(reg_name) or legacy
    if raw:
        p = Path(os.path.expandvars(raw))
    else:
        p = (known_folder(known_guid) or (Path.home() / fallback)) / "Echo"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:  # e.g. a drive that is no longer connected: fall back to the default
        p = (known_folder(known_guid) or (Path.home() / fallback)) / "Echo"
        p.mkdir(parents=True, exist_ok=True)
    return p


def videos_folder(cfg):
    return _folder("VideosFolder", "18989B1D-99B5-455B-841C-AB7C74E4DDFC", "Videos", cfg.get("save_folder", ""))


def screenshots_folder(cfg):
    """Screenshots go in the same folder as videos (one folder for all captures)."""
    return videos_folder(cfg)


def captures_folder(cfg):
    return videos_folder(cfg)


def find_ffmpeg(name):
    here = Path(sys.executable).parent if FROZEN else HERE
    for bundled in (here / "ffmpeg.exe", Path(getattr(sys, "_MEIPASS", here)) / "ffmpeg.exe"):
        if bundled.exists():
            return str(bundled)
    found = shutil.which(name)
    if found:
        return found
    pkgs = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    for hit in sorted(pkgs.glob("*FFmpeg*/**/bin/ffmpeg.exe"), reverse=True):
        return str(hit)
    return None


# ----------------------------------------------------------------------------
# Updates
# ----------------------------------------------------------------------------
# Where Echo looks for new versions. Either a GitHub repository ("owner/name": Echo reads its
# latest release and downloads the Echo-Setup .exe attached to it), or UPDATE_URL: any web address
# serving {"version": "2.2.0", "url": "https://.../Echo-Setup.exe", "notes": "...", "sha256": "..."}.
UPDATE_REPO = "Echocapture/echo"
SUPPORT_URL = "https://ko-fi.com/echocapture"    # "Support Echo on Ko-fi" in the tray menu
# "Report a bug" in Settings: GitHub's bug form, with this version already filled in
BUG_URL = ("https://github.com/Echocapture/echo/issues/new?template=bug_report.yml&version="
           + APP_VERSION.replace(" ", "%20"))
UPDATE_URL = ""
UPDATE_FEED = (os.environ.get("ECHO_UPDATE_FEED") or UPDATE_URL
               or (f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest" if UPDATE_REPO else ""))
UPDATE_DIR = DATA / "update"


def version_tuple(v):
    return tuple(int(n) for n in re.findall(r"\d+", str(v))[:4]) or (0,)


def _web(url, timeout):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": f"Echo/{APP_VERSION.replace(' ', '-')}",
                                               "Accept": "application/vnd.github+json, application/json, */*"})
    return urllib.request.urlopen(req, timeout=timeout)


def release_changes(body, limit=12):
    """The list of changes in a release's text, as plain lines: one per "- " bullet (or per line
    when there are no bullets), with Markdown (**bold**, [links](...), headings) removed."""
    lines = [ln.strip() for ln in str(body or "").replace("\r", "").splitlines()]
    bullets = [ln for ln in lines if ln[:2] in ("- ", "* ", "+ ") or ln.startswith("\u2022")]
    out = []
    for ln in (bullets or [ln for ln in lines if ln and not ln.startswith("#")]):
        ln = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", ln.lstrip("-*+\u2022 \t"))
        ln = re.sub(r"(\*\*|__|`)", "", ln).strip()
        if ln and not set(ln) <= set("-=_*") and not ln.lower().startswith("full changelog"):
            out.append(ln)
    return out[:limit]


def fetch_update_info(feed=None, timeout=10):
    """The newest version on offer as {"version", "url", "notes", "size", "sha256"}, or None."""
    feed = feed or UPDATE_FEED
    if not feed:
        return None
    with _web(feed, timeout) as r:
        data = json.loads(r.read(2_000_000).decode("utf-8"))
    if "tag_name" in data:  # a GitHub release
        if data.get("draft") or data.get("prerelease"):
            return None
        exes = [a for a in data.get("assets", []) if str(a.get("name", "")).lower().endswith(".exe")]
        asset = next((a for a in exes if "setup" in a["name"].lower()), exes[0] if exes else None)
        if not asset:
            return None
        # tags can't hold spaces: "Beta-V36" is shown as "Beta V36" (only its number is compared)
        version = str(data["tag_name"]).lstrip("vV").strip().replace("-", " ")
        notes = str(data.get("name") or "").strip()
        if not notes or notes.lower().lstrip("v") == version.lower() or notes.lower() in (f"echo {version}",
                                                                                          f"echo v{version}"):
            notes = next((ln.strip(" #*-\t") for ln in str(data.get("body") or "").splitlines()
                          if ln.strip(" #*-\t")), "")
        digest = str(asset.get("digest") or "")
        info = {"version": version, "url": asset["browser_download_url"], "notes": notes,
                "size": asset.get("size"), "sha256": digest[7:] if digest.startswith("sha256:") else "",
                "changes": release_changes(data.get("body"))}
    else:
        info = {"version": str(data["version"]), "url": str(data["url"]), "notes": str(data.get("notes") or ""),
                "size": data.get("size"), "sha256": str(data.get("sha256") or ""),
                "changes": [str(c) for c in data.get("changes") or []][:12]}
    # only ever download over https (plain http is allowed just for testing on this PC)
    if not (info["url"].startswith("https://") or info["url"].startswith(("http://127.0.0.1", "http://localhost"))):
        return None
    return info


RELEASES_PAGE = f"https://github.com/{UPDATE_REPO}/releases" if UPDATE_REPO else ""
NEWS_CACHE = DATA / "whatsnew.json"


def fetch_whats_new(version=None, timeout=10):
    """The changes in `version` (the one you have), from its GitHub release. Kept on disk once
    read, so it opens instantly (and offline) next time. Raises if it can't be read."""
    version = version or APP_VERSION
    try:
        cached = json.loads(NEWS_CACHE.read_text(encoding="utf-8"))
        if cached.get("version") == version and cached.get("changes") and isinstance(cached["changes"], list):
            return [str(c) for c in cached["changes"]]
    except (OSError, ValueError, AttributeError):
        pass
    if not UPDATE_REPO:
        raise RuntimeError("no release page")
    tag = version.replace(" ", "-")
    with _web(f"https://api.github.com/repos/{UPDATE_REPO}/releases/tags/{tag}", timeout) as r:
        data = json.loads(r.read(2_000_000).decode("utf-8"))
    changes = release_changes(data.get("body")) or ["Fixes and improvements."]
    try:
        NEWS_CACHE.write_text(json.dumps({"version": version, "changes": changes}), encoding="utf-8")
    except OSError:
        pass
    return changes


def download_update(info, progress=lambda got, total: None):
    """Download the new installer into Echo's data folder and make sure it arrived whole."""
    import hashlib
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    out = UPDATE_DIR / f"Echo-Setup-{re.sub(r'[^0-9A-Za-z.]', '', info['version'])}.exe"
    part = out.with_suffix(".part")
    h, got = hashlib.sha256(), 0
    try:
        with _web(info["url"], 30) as r, open(part, "wb") as f:
            total = int(r.headers.get("Content-Length") or info.get("size") or 0)
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                progress(got, total)
        if (total and got != total) or (info.get("size") and got != int(info["size"])):
            raise IOError("The download was cut short.")
        if info.get("sha256") and h.hexdigest().lower() != info["sha256"].lower():
            raise IOError("The download didn't match the release.")
        with open(part, "rb") as f:
            if f.read(2) != b"MZ":
                raise IOError("The download isn't an installer.")
    except Exception:
        part.unlink(missing_ok=True)
        raise
    part.replace(out)
    return out


def clean_old_updates():
    for f in list(UPDATE_DIR.glob("*.exe")) + list(UPDATE_DIR.glob("*.part")):
        try:
            f.unlink()
        except OSError:
            pass


def say_length(sec):
    sec = int(round(sec))
    if sec < 60:
        return f"{sec} seconds"
    m, s = divmod(sec, 60)
    if s == 0:
        return f"{m} minute" + ("" if m == 1 else "s")
    return f"{m}:{s:02d}"


def short_length(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    return f"{sec // 60}m" if sec % 60 == 0 else f"{sec // 60}:{sec % 60:02d}"


def clock(sec):
    sec = max(0, int(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def same_hotkey(a, b):
    """Ctrl+Alt+C and Alt+Ctrl+C are the same keys."""
    return bool(a) and bool(b) and set(a.lower().split("+")) == set(b.lower().split("+"))


def write_whole(path, write):
    """write(tmp) to a ".part" file next to `path`, then rename it into place: the gallery
    (and anything else watching the folder) never sees a half-written picture."""
    path = Path(path)
    tmp = path.with_name(path.name + ".part")
    try:
        write(tmp)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def stamp(t):
    return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H-%M-%S")


_name_lock = threading.Lock()
_names_taken = set()    # file names handed out to saves that may still be writing


# ----------------------------------------------------------------------------
# Recorder: rolling buffer of short .ts segments, written by one ffmpeg process
# ----------------------------------------------------------------------------
# a faster way that turned out not to work here falls back to the plainer way for the same card
ENCODER_FALLBACK = {"amf_direct": ["amf"], "qsv_direct": ["qsv"], "nvenc_cuda": ["nvenc"]}


class Recorder:
    SEG = 4  # seconds per buffer segment
    SEG_RE = re.compile(r"seg_(\d+)\.ts$")
    # In the pieces the sound is stored this much later than its picture, and saving moves it
    # back. ffmpeg pauses the picture capture (lost pictures) whenever the sound's times are more
    # than ~0.1 s behind the picture's, and the sound always arrives ~0.1 s late (it's mixed a
    # little behind so it's complete); stored a bit late, it's never behind.
    SOUND_LATE = 0.15
    LIST = "pieces.csv"      # ffmpeg's own list of the pieces: name, start, end (seconds)

    def __init__(self, cfg, ffmpeg):
        self.cfg = cfg
        self.ff = ffmpeg
        self.stop_evt = threading.Event()
        self.proc = None
        self.session = None
        self.encoder = None
        self.grab = "old"        # how the screen is captured: "new" or "old" (see NEW_CAPTURE)
        self._expected_stop = False
        self.status = "starting"
        self.rec_start = None
        self._protect = []
        self._lock = threading.Lock()
        self._sigs = {}          # buffer folder -> how it was recorded (to know what can be joined)
        self._times = {}         # buffer folder -> when its pieces start (see _piece_time)
        self._epochs = {}        # buffer folder -> clock time its pictures and sound count from
        self._times_lock = threading.Lock()

    # -- lifecycle --------------------------------------------------------
    def start(self):
        shutil.rmtree(BUFFER_ROOT, ignore_errors=True)
        BUFFER_ROOT.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._supervise, daemon=True, name="recorder").start()
        threading.Thread(target=self._cleanup_loop, daemon=True, name="cleanup").start()

    def stop(self):
        self.stop_evt.set()
        p = self.proc
        if p and p.poll() is None:
            try:
                p.kill()
                p.wait(5)
            except Exception:
                pass

    # -- capture ----------------------------------------------------------
    def _video_args(self, enc, grab=None):
        c = self.cfg
        grab = grab or self.grab
        fps, q, mb = int(c["fps"]), str(c["quality"]), bitrate_cap(c)
        (w, h), screen = recording_size(c)
        shrink = (w, h) != screen
        # Smaller resolution: the picture is copied off the graphics card and shrunk on a few CPU
        # threads (the graphics-card scalers can't read Windows' screen-capture frames), with
        # standard HD colour tags so every player shows the colours right.
        threads = ["-filter_threads", str(max(2, min(8, (os.cpu_count() or 4) // 2)))] if shrink else []
        sc = f"scale=w={w}:h={h}:flags=bilinear:out_color_matrix=bt709:out_range=tv,"
        tags = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                "-color_range", "tv"] if shrink else []
        # every picture the screen shows, then the `fps` ones that fall nearest each 1/fps
        # of a second. A picture that lands right on the edge between two could flip back and
        # forth (judder when the game's rate is a whole multiple of `fps`), so the edges shift
        # a little away from pictures that come too close to them.
        pick = (f"setpts='st(1,T*{fps}-ld(0));st(2,floor(ld(1)+0.5));st(3,ld(1)-ld(2));"
                f"st(0,ld(0)+0.08*(gt(ld(3),0.42)-lt(ld(3),-0.42)));"
                f"st(0,ld(0)-sgn(ld(0))*gt(abs(ld(0)),0.75));ld(2)/{fps}/TB',fps={fps}")
        if grab == "new":
            mon = screens()
            hmon = mon[int(c["monitor"])][0] if 0 <= int(c["monitor"]) < len(mon) else mon[0][0]
            src = [*threads, "-f", "lavfi", "-i",
                   f"gfxcapture=hmonitor={int(hmon or 0)}:max_framerate=1000:capture_cursor=1,{pick}"]
        else:
            src = [*threads, "-f", "lavfi",
                   "-i", f"ddagrab=output_idx={int(c['monitor'])}:framerate=480:dup_frames=0:draw_mouse=1,{pick}"]
        dl = "hwdownload,format=bgra," + (sc if shrink else "")
        download = ["-vf", dl + "format=nv12"]
        rate = ["-maxrate", f"{mb}M", "-bufsize", f"{mb * 2}M"]
        gop = ["-g", str(fps), "-bf", "0"]
        nvenc = ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", q, "-b:v", "0", *rate, *gop]
        if enc == "nvenc_cuda":     # NVIDIA, smaller resolution: shrunk on the graphics card (CUDA)
            # instead of on the CPU - about half the CPU use, steadier, and a little sharper. (The
            # card converts the colours itself, so no colour tags are forced here.)
            # (hwupload_cuda opens the card itself: a device given to ffmpeg for all filters also went
            # to the screen capture, which can't use it, and this way of shrinking never started)
            return src, ["-vf", f"hwdownload,format=bgra,hwupload_cuda,scale_cuda=w={w}:h={h}", *nvenc]
        if enc == "nvenc":
            return src, [*(download if shrink else []), *tags, *nvenc]
        hd = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
        if enc == "amf_direct":     # AMD at full size: the captured frames go straight to the encoder,
            # which turns them into video itself (nothing copied through the CPU)
            return src, [*hd, "-c:v", "h264_amf", "-quality", "speed", "-rc", "vbr_peak",
                         "-b:v", f"{mb // 2}M", *rate, *gop]
        if enc == "amf":     # (AMD's encoder takes the screen's own colour format: no CPU conversion)
            amf_in = download if shrink else ["-vf", "hwdownload,format=bgra", *hd]
            return src, [*amf_in, *tags, "-c:v", "h264_amf", "-quality", "speed", "-rc", "vbr_peak",
                         "-b:v", f"{mb // 2}M", *rate, *gop]
        if enc == "qsv_direct":     # Intel: frames stay on the graphics chip, which also shrinks them
            vpp = f",vpp_qsv=w={w}:h={h}:format=nv12" if shrink else ""
            return src, ["-vf", f"hwmap=derive_device=qsv,format=qsv{vpp}", *hd, "-c:v", "h264_qsv",
                         "-preset", "veryfast", "-global_quality", q, *rate, *gop]
        if enc == "qsv":
            return src, [*download, *tags, "-c:v", "h264_qsv", "-preset", "veryfast",
                         "-global_quality", q, *rate, *gop]
        if enc == "cpu":
            return src, ["-vf", dl + "format=yuv420p", *tags, "-c:v", "libx264",
                         "-preset", "veryfast", "-crf", q, *rate, *gop]
        # "gdi": old-style capture for machines where Desktop Duplication is unavailable
        # (only the chosen screen: "desktop" alone is all of them side by side in one picture)
        mon = screens()
        area = []
        if mon:
            _, x, y, gw, gh = mon[int(c["monitor"])] if 0 <= int(c["monitor"]) < len(mon) else mon[0]
            area = ["-offset_x", str(x), "-offset_y", str(y), "-video_size", f"{gw // 2 * 2}x{gh // 2 * 2}"]
        gdi = [*threads, "-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1", *area, "-i", "desktop"]
        return gdi, ["-vf", (sc if shrink else "") + "format=yuv420p", *tags, "-c:v", "libx264",
                     "-preset", "veryfast", "-crf", q, *rate, *gop]

    def pick_encoder(self):
        wanted = self.cfg.get("encoder", "auto")
        # graphics-card encoders first (NVIDIA, AMD, Intel), each with its fastest way tried first;
        # the CPU only when none works. A short test recording picks the first that works here.
        order = (["nvenc_cuda", "nvenc", "amf_direct", "amf", "qsv_direct", "qsv", "cpu", "gdi"] if wanted == "auto"
                 else ["nvenc_cuda", "nvenc"] if wanted == "nvenc" else [wanted, *ENCODER_FALLBACK.get(wanted, [])])
        size, screen = recording_size(self.cfg)
        if size != screen and "amf_direct" in order:
            order.remove("amf_direct")      # shrinking needs the frames on the CPU for AMD anyway
        if size == screen and "nvenc_cuda" in order:
            order.remove("nvenc_cuda")      # full size: NVIDIA takes the frames straight from the screen
        nudge = self._nudger()
        nudge.on = True        # (the test needs pictures even if the screen is still)
        try:
            for enc in order:
                # the newer capture gets a second try, a moment later: ffmpeg's can crash when
                # another program starts capturing the same screen at the same instant
                tries = ("new", "new", "old") if NEW_CAPTURE and enc != "gdi" else ("old",)
                for n, grab in enumerate(tries):
                    if n and grab == tries[n - 1] and self.stop_evt.wait(1):
                        break
                    src, vmap, vargs = as_graph(*self._video_args(enc, grab))
                    cmd = [self.ff, "-hide_banner", "-loglevel", "error", *src, "-map", vmap,
                           "-frames:v", "5", *vargs, "-f", "null", "-"]
                    try:
                        r = subprocess.run(cmd, capture_output=True, timeout=20, creationflags=NO_WINDOW)
                        if r.returncode == 0:
                            log.info("using encoder %s, %s screen capture", enc, grab)
                            self.grab = grab
                            return enc
                        log.info("encoder %s (%s capture) unavailable (%s): %s", enc, grab, r.returncode,
                                 r.stderr.decode(errors="ignore")[-300:])
                    except Exception as e:
                        log.info("encoder %s (%s capture) failed: %s", enc, grab, e)
        finally:
            nudge.close()
        raise RuntimeError("No working screen capture / video encoder found.")

    def _nudger(self):
        mon = screens()
        i = int(self.cfg.get("monitor", 0))
        _, x, y, _, _ = mon[i] if 0 <= i < len(mon) else (mon[0] if mon else (0, 0, 0, 0, 0))
        return Nudger(x, y)

    def _watch_pictures(self, proc, nudge):
        """Read ffmpeg's progress. While no new picture comes in, flicker the nudge window; if the
        screen still sends nothing (it's asleep or off), start the capture again after a while,
        so it doesn't catch up on minutes of the same picture when the screen comes back."""
        last, since = -1, time.monotonic()
        for line in iter(proc.stdout.readline, b""):
            m = re.match(rb"frame=(\d+)", line)
            if not m:
                continue
            n, now = int(m.group(1)), time.monotonic()
            if n != last:
                last, since = n, now
            nudge.on = now - since > 0.4
            if now - since > 10 and proc.poll() is None:
                log.info("no pictures from the screen for 10 s; starting the capture again")
                self._expected_stop = True
                proc.kill()

    def _supervise(self):
        try:
            self.encoder = self.pick_encoder()
        except Exception as e:
            self.status = f"error: {e}"
            log.error(self.status)
            return
        quick_fails = 0
        while not self.stop_evt.is_set():
            began = time.monotonic()
            self._expected_stop = False
            self._run_session()
            # back quickly after a one-off stop (less gameplay missing); slower if it keeps failing
            quick_fails = quick_fails + 1 if time.monotonic() - began < 15 else 0
            if self._expected_stop:
                quick_fails = 0
            if quick_fails >= 3 and self.grab == "new":     # passed the test, fails for real
                log.warning("the newer screen capture keeps stopping, using the older one")
                self.grab, quick_fails = "old", 0
            if quick_fails >= 3 and self.encoder in ENCODER_FALLBACK:   # passed the test, fails for real
                log.warning("encoder %s keeps stopping, using %s", self.encoder, ENCODER_FALLBACK[self.encoder][0])
                self.encoder, quick_fails = ENCODER_FALLBACK[self.encoder][0], 0
            if self.stop_evt.wait((0.3, 1, 3, 10)[min(quick_fails, 3)]):
                break
            log.warning("capture stopped unexpectedly, restarting")

    def _run_session(self):
        sid = time.strftime("%Y%m%d-%H%M%S")
        d, n = BUFFER_ROOT / sid, 1
        while d.exists():        # restarted within the same second: never write over those pieces
            n += 1
            d = BUFFER_ROOT / f"{sid}-{n}"
        d.mkdir(parents=True, exist_ok=True)
        src, vargs = self._video_args(self.encoder)
        audio = any(bool(self.cfg.get(k)) for k in ("record_audio", "record_mic"))
        # After a restart (ffmpeg crashed, or a game changed the screen mode) the gameplay from
        # before stays saveable: earlier pieces recorded the same way are kept and joined on
        # save. Pieces that can't be joined (the screen size changed) are dropped.
        sig = (tuple(src), tuple(vargs), audio, recording_size(self.cfg)[0])
        self._sigs[d.name] = sig
        self.session = d      # before anything else looks: the cleanup never removes the current one
        for old in BUFFER_ROOT.iterdir():
            if old != d and self._sigs.get(old.name) != sig:
                shutil.rmtree(old, ignore_errors=True)
                self._sigs.pop(old.name, None)
        # Captured in a filter graph, the pictures' times no longer start where the sound's do
        # (ffmpeg starts the sound first), so both are timed by the clock instead: seconds since
        # `epoch`, when ffmpeg is started. The sound engine counts its samples from then too.
        epoch, self._audio_start = round(time.time(), 3), time.monotonic() - self.SOUND_LATE
        src, vmap, vargs = as_graph(src, vargs, epoch)
        clock = vmap == "[v]"
        cmd = [self.ff, "-hide_banner", "-loglevel", "error", *(["-copyts"] if clock else []), *src]
        if audio:
            cmd += ["-thread_queue_size", "4096",
                    "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "pipe:0"]
        a_in = 0 if clock else 1
        cmd += ["-map", vmap] + (["-map", f"{a_in}:a", "-af", "aresample=async=1000",
                                  "-c:a", "aac", "-b:a", "192k"] if audio else [])
        cmd += vargs
        # write every frame to disk straight away: on a still screen (a pause menu, a sleeping
        # monitor) so little comes in that ffmpeg otherwise held the last seconds back, and a
        # clip saved right then lost its end (and a black-screen screenshot had nothing to use)
        # (it has to be set on the pieces themselves: a plain -flush_packets doesn't reach them)
        cmd += ["-f", "segment", "-segment_time", str(self.SEG), "-segment_format", "mpegts",
                "-segment_format_options", "flush_packets=1",
                # numbered, not named by the clock: after a hiccup ffmpeg catches up by writing several
                # pieces within a second, and with the same name they replaced each other (holes in clips)
                "-segment_list", str(d / self.LIST), "-segment_list_type", "csv", str(d / "seg_%06d.ts")]
        log.info("starting capture: %s", " ".join(cmd))
        if clock:     # progress lines, to see when pictures stop coming (see _watch_pictures)
            cmd[1:1] = ["-progress", "pipe:1", "-stats_period", "0.25"]
        with open(DATA / "ffmpeg.log", "ab") as errlog:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE if audio else subprocess.DEVNULL, bufsize=0,
                stdout=subprocess.PIPE if clock else subprocess.DEVNULL, stderr=errlog, creationflags=NO_WINDOW)
        kill_with_us(self.proc)
        nudge = self._nudger() if clock else None
        if clock:
            threading.Thread(target=self._watch_pictures, args=(self.proc, nudge), daemon=True,
                             name="pictures").start()
        self.session = d
        if clock:
            self._epochs[d.name] = epoch
        self.status = "recording"
        if audio:
            threading.Thread(target=self._audio_loop, args=(self.proc, self._audio_start if clock else None),
                             daemon=True,
                             name="audio").start()
        self.proc.wait()
        if nudge:
            nudge.close()
        self.status = "restarting"

    def _audio_loop(self, proc, start=None):
        """Feed game sound (and, if turned on, voice chat + microphone) into ffmpeg."""
        try:
            import echo_audio
        except Exception:
            log.exception("audio libraries missing; recording video only")
            return

        class _Stopped:  # "stop" for the audio engine: Echo stopping or ffmpeg exiting
            def is_set(_):
                return self.stop_evt.is_set() or proc.poll() is not None

            def wait(_, timeout):
                end = time.monotonic() + timeout
                while time.monotonic() < end and not _.is_set():
                    time.sleep(0.05)
                return _.is_set()

        engine = echo_audio.AudioEngine(
            proc.stdin.write, _Stopped(),
            game=bool(self.cfg.get("record_audio", True)),
            mic=bool(self.cfg.get("record_mic", False)),
            mic_gain=float(self.cfg.get("mic_volume", 1.0)),
            mic_name=str(self.cfg.get("mic_device", "")), start=start)
        try:
            engine.run()
        except (BrokenPipeError, OSError):
            pass
        except Exception:
            log.exception("audio engine stopped")

    # -- buffer bookkeeping -------------------------------------------------
    def _piece_time(self, folder, i):
        """When piece number `i` of a buffer folder starts (wall clock), or None if not known yet:
        when the first piece was made, plus the piece's place in the recording."""
        with self._times_lock:
            c = self._times.setdefault(folder.name, {"t0": None, "read": 0, "start": {}, "next": (0, 0.0)})
            if c["t0"] is None and folder.name in self._epochs:
                c["t0"] = self._epochs[folder.name]      # times in the list are from the epoch
            if c["t0"] is None:
                try:
                    c["t0"] = (folder / "seg_000000.ts").stat().st_ctime
                except OSError:
                    return None
            if i not in c["start"] and i != c["next"][0]:
                self._read_list(folder, c)
            n, t = c["next"]
            return c["t0"] + (c["start"][i] if i in c["start"] else t + (i - n) * self.SEG)

    def _read_list(self, folder, c):
        """Read the lines ffmpeg added to its list since last time."""
        try:
            with open(folder / self.LIST, "rb") as f:
                f.seek(c["read"])
                new = f.read()
        except OSError:
            return
        new = new[:new.rfind(b"\n") + 1]
        c["read"] += len(new)
        for line in new.decode("ascii", errors="ignore").splitlines():
            name, _, times = line.partition(",")
            m = self.SEG_RE.match(name)
            try:
                start, end = map(float, times.split(","))
            except ValueError:
                continue
            if m and int(m.group(1)) == 0 and folder.name in self._epochs:
                start = max(0.0, end - self.SEG)   # the list gives the first piece 0, but it's cut
                                                   # one piece-length after its first picture
            if m:
                c["start"][int(m.group(1))] = start
                c["next"] = (int(m.group(1)) + 1, end)

    def segments(self):
        """(start time, path) of every buffered piece, oldest first: the current capture's,
        plus any kept from before a restart (see _run_session)."""
        d = self.session
        if not d or not d.exists():
            return []
        out = []
        for folder in [d] + [Path(BUFFER_ROOT / n) for n in list(self._sigs) if n != d.name]:
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                m = self.SEG_RE.match(name)
                if m:
                    t = self._piece_time(folder, int(m.group(1)))
                    if t is not None:
                        out.append((t, folder / name))
        out.sort()
        return out

    def _ff_input(self, chosen):
        """ffmpeg input arguments, the folder to run in and the list file (yours to delete) that
        join these pieces end to end.
        Pieces of one capture are glued as one stream; pieces from before a restart go in
        through a list, so ffmpeg lines their timestamps up."""
        groups = []
        for _, p in chosen:
            # (at most 3,500 at a time, about 4 hours: ffmpeg can't have more files open at once)
            if groups and groups[-1][0] == p.parent and len(groups[-1][1]) < 3500:
                groups[-1][1].append(p.name)
            else:
                groups.append((p.parent, [p.name]))
        # The names go in a file, not on the command line: Windows allows 32,767 characters there,
        # which a recording of an hour or two goes past (it then couldn't be saved at all).
        lst = BUFFER_ROOT / f"join-{threading.get_ident()}-{time.monotonic_ns()}.txt"
        if len(groups) == 1:
            lst.write_text("\n".join(groups[0][1]) + "\n", encoding="utf-8")
            return ["-i", f"concatf:../{lst.name}"], groups[0][0], lst
        lst.write_text("".join(f"file 'concat:{'|'.join(f'{d.name}/{n}' for n in names)}'\n"
                               for d, names in groups), encoding="utf-8")
        return ["-f", "concat", "-safe", "0", "-protocol_whitelist", "file,concat",
                "-i", lst.name], BUFFER_ROOT, lst

    def buffered_seconds(self, at=None):
        segs = self.segments()
        if not segs:
            return 0.0
        return max(0.0, (at or time.time()) - segs[0][0])

    def _protect_from(self, t):
        with self._lock:
            self._protect.append(t)

    def _unprotect(self, t):
        with self._lock:
            if t in self._protect:
                self._protect.remove(t)

    def _cleanup_loop(self):
        while not self.stop_evt.wait(5):
            try:
                keep_from = time.time() - float(self.cfg["buffer_minutes"]) * 60 - 2 * self.SEG
                with self._lock:
                    protect = list(self._protect)
                if self.rec_start:
                    protect.append(self.rec_start)
                for p in protect:
                    keep_from = min(keep_from, p - 2 * self.SEG)
                segs = self.segments()
                for (t, path), (t_next, _) in zip(segs, segs[1:]):
                    if t_next < keep_from:
                        try:
                            path.unlink()
                        except OSError:
                            pass  # still being read by an export; try again later
                # folders kept from before a restart, once all their pieces are too old
                left = {p.parent.name for _, p in self.segments()}
                for name in list(self._sigs):
                    if self.session and name != self.session.name and name not in left:
                        shutil.rmtree(BUFFER_ROOT / name, ignore_errors=True)
                        self._sigs.pop(name, None)
                        self._times.pop(name, None)
            except Exception:
                log.exception("cleanup error")

    # -- exports ------------------------------------------------------------
    def _span(self, a, b):
        segs = [s for s in self.segments() if s[0] <= b]
        if not segs:
            raise RuntimeError("Nothing has been recorded yet.")
        first = 0
        for i, (t, _) in enumerate(segs):
            if t <= a:
                first = i
        chosen = segs[first:]
        start = max(a, chosen[0][0])
        return chosen, start - chosen[0][0], start

    def export(self, a, b, out):
        """Save [a, b] (wall-clock seconds) from the buffer to out (.mp4). Returns length."""
        self._protect_from(a)
        try:
            while time.time() < b + 1.5:  # let the encoder flush the last moments
                time.sleep(0.2)
            chosen, ss, start = self._span(a, b)
            # The picture can only begin on a key frame (one a second, from the start of each
            # piece). Begin there, or the clip would open with sound but no picture yet.
            early = ss % 1.0
            ss, start = ss - early, start - early
            dur = b - start
            if dur < 1:
                raise RuntimeError("Nothing has been recorded yet.")
            tmp = out.with_name(out.name + ".part")
            # +faststart writes the clip and then rewrites it, so on a slow drive (a USB hard
            # drive, a network share) build it on the buffer's drive and copy it over once.
            stage = self._stage_path(out, chosen)
            built = stage or tmp
            inp, cwd, lst = self._ff_input(chosen)
            # sound stored late (see SOUND_LATE): read it from that much further on
            late = self.SOUND_LATE if chosen[0][1].parent.name in self._epochs else 0
            sound = ["-ss", f"{ss + late:.3f}", *inp, "-map", "1:a?"] if late else ["-map", "0:a?"]
            try:
                cmd = [self.ff, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{ss:.3f}", *inp,
                       *sound[:-2], "-t", f"{dur:.3f}", "-map", "0:v", *sound[-2:], "-c", "copy",
                       "-movflags", "+faststart", "-f", "mp4", str(built)]
                r = subprocess.run(cmd, cwd=cwd, capture_output=True, creationflags=NO_WINDOW,
                                   timeout=900 + sum(p.stat().st_size for _, p in chosen) / 10e6)
                if r.returncode != 0 or not built.exists():
                    raise RuntimeError(r.stderr.decode(errors="ignore")[-400:] or "ffmpeg failed")
                if chosen[0][1].parent != chosen[-1][1].parent:   # joined across a restart: the moments while it restarted aren't in the clip
                    dur = media.probe(self.ff, built)[0] or dur
                if stage:
                    shutil.copyfile(stage, tmp)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            finally:
                lst.unlink(missing_ok=True)
                if stage:
                    stage.unlink(missing_ok=True)
            media.safe_replace(tmp, out)
            return dur
        finally:
            self._unprotect(a)

    def _stage_path(self, out, chosen):
        """Where to build a clip that is saved to another drive than the buffer's, or None to
        build it in place (same drive, or not enough free space for it here)."""
        if os.path.splitdrive(str(out))[0].lower() == os.path.splitdrive(str(DATA))[0].lower():
            return None
        try:
            folder = DATA / "saving"
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob("*.mp4"):   # left over from a save that was cut short
                if time.time() - old.stat().st_mtime > 3600:
                    old.unlink(missing_ok=True)
            need = sum(p.stat().st_size for _, p in chosen) + 1024 ** 3
            if shutil.disk_usage(folder).free < need:
                return None
            return folder / f"{uuid.uuid4().hex}.mp4"
        except OSError:
            return None

    def frame_at(self, t, out):
        """Grab a single frame from the buffer (used when a normal screenshot comes out black)."""
        while time.time() < t + 1.5:
            time.sleep(0.2)
        # the piece holding that moment and the one before it (the newest piece can be too freshly
        # started for ffmpeg to open; then the moment just before it is the best there is)
        chosen, _, _ = self._span(t - self.SEG - 0.1, t)
        chosen = [c for c in chosen if c[1].parent == chosen[-1][1].parent] or chosen   # one capture
        base = [self.ff, "-hide_banner", "-loglevel", "error", "-y"]
        png = ["-f", "image2", "-c:v", "png", str(out)]
        r = None
        for pieces in (chosen, chosen[:-1]):
            if not pieces:
                continue
            inp, cwd, lst = self._ff_input(pieces)
            ss = max(0.0, t - pieces[0][0])
            try:
                r = subprocess.run(base + ["-ss", f"{ss:.3f}", *inp, "-frames:v", "1"] + png, cwd=cwd,
                                   capture_output=True, timeout=60, creationflags=NO_WINDOW)
                if not out.exists():
                    # Nothing at that exact moment (the screen didn't change, so few frames were
                    # stored): take the last frame there is instead.
                    r = subprocess.run(base + [*inp, "-update", "1"] + png, cwd=cwd, capture_output=True,
                                       timeout=60, creationflags=NO_WINDOW)
            finally:
                lst.unlink(missing_ok=True)
            if out.exists():
                return
        raise RuntimeError((r.stderr.decode(errors="ignore")[-400:] if r else "") or "ffmpeg failed")


# ----------------------------------------------------------------------------
# UI drawing: windows with real per-pixel transparency, rendered with Pillow
# ----------------------------------------------------------------------------
import io

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

import echo_media as media


class BlendDraw(ImageDraw.ImageDraw):
    """Draws see-through colours OVER what's there. Pillow replaces the pixels instead, so on a
    solid panel dimmed text (white at 70%) became see-through letters: the desktop behind showed
    through them (pink labels over a red wallpaper). Solid colours draw as usual."""

    _BOX_KEYS = ("spacing", "align", "direction", "features", "language", "stroke_width",
                 "embedded_color", "font_size")

    def __init__(self, im):
        super().__init__(im)
        self._img = im

    def _over(self, box, colors, paint):
        """Paint on a clear layer the size of `box`, then lay it on. False if nothing's see-through."""
        if not any(isinstance(c, tuple) and len(c) == 4 and c[3] < 255 for c in colors):
            return False
        W, H = self._img.size
        x0, y0 = max(0, int(box[0]) - 2), max(0, int(box[1]) - 2)
        x1, y1 = min(W, int(box[2]) + 3), min(H, int(box[3]) + 3)
        if x1 > x0 and y1 > y0:
            first = next(c for c in colors if isinstance(c, tuple))
            layer = Image.new("RGBA", (x1 - x0, y1 - y0), (*first[:3], 0))  # (no dark rim on edges)
            paint(ImageDraw.ImageDraw(layer), -x0, -y0)
            self._img.alpha_composite(layer, (x0, y0))
        return True

    def text(self, xy, text, fill=None, font=None, anchor=None, **kw):
        if isinstance(fill, tuple) and len(fill) == 4 and fill[3] < 255:
            a = fill[3]
            box = self.textbbox(xy, text, font=font, anchor=anchor,
                                **{k: v for k, v in kw.items() if k in self._BOX_KEYS})

            def paint(d, ox, oy):
                d.text((xy[0] + ox, xy[1] + oy), text, fill=(*fill[:3], 255), font=font, anchor=anchor, **kw)
                d._image.putalpha(d._image.getchannel("A").point(lambda v: v * a // 255))
            if self._over(box, (fill,), paint):
                return
        super().text(xy, text, fill=fill, font=font, anchor=anchor, **kw)

    def _shape(self, name, xy, kw, pad=0):
        pts = list(xy) if not isinstance(xy[0], (int, float)) else [xy[i:i + 2] for i in range(0, len(xy), 2)]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        box = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)

        def paint(d, ox, oy):
            getattr(ImageDraw.ImageDraw, name)(d, [(x + ox, y + oy) for x, y in pts], **kw)
        if not self._over(box, (kw.get("fill"), kw.get("outline")), paint):
            getattr(super(), name)(xy, **kw)

    def rectangle(self, xy, **kw):
        self._shape("rectangle", xy, kw)

    def rounded_rectangle(self, xy, **kw):
        self._shape("rounded_rectangle", xy, kw)

    def ellipse(self, xy, **kw):
        self._shape("ellipse", xy, kw)

    def line(self, xy, **kw):
        self._shape("line", xy, kw, pad=kw.get("width", 1))

gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)


class _BMIH(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class _Blend(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


user32.GetDC.restype = wintypes.HDC
user32.GetDC.argtypes = [wintypes.HWND]
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.SIZE),
    wintypes.HDC, ctypes.POINTER(wintypes.POINT), wintypes.DWORD, ctypes.POINTER(_Blend), wintypes.DWORD]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]

WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80000, 0x80, 0x08000000


_fine_users = [0]


def fine_timers(on):
    """Precise 1 ms timers while something animates. Windows' default 15.6 ms ticks cap the
    slides and fades at ~64 frames a second; switched back the moment no animation runs."""
    try:
        if on:
            if _fine_users[0] == 0:
                ctypes.windll.winmm.timeBeginPeriod(1)
            _fine_users[0] += 1
        elif _fine_users[0] > 0:
            _fine_users[0] -= 1
            if _fine_users[0] == 0:
                ctypes.windll.winmm.timeEndPeriod(1)
    except (OSError, AttributeError):
        pass


class LayeredWindow:
    """A borderless, always-on-top window whose whole look is one Pillow RGBA image."""

    def __init__(self, root, activate=True, shareable=False):
        self.top = tk.Toplevel(root)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.top.geometry("1x1+-32000+-32000")
        self.top.update_idletasks()
        self.hwnd = int(self.top.wm_frame(), 16)
        ex = user32.GetWindowLongPtrW(self.hwnd, -20) | WS_EX_LAYERED | WS_EX_TOOLWINDOW
        if not activate:
            ex |= WS_EX_NOACTIVATE
        user32.SetWindowLongPtrW(self.hwnd, -20, ex)
        exclude_from_capture(self.hwnd, shareable)
        self.x = self.y = 0
        self.alpha = 0
        self.size = (0, 0)
        self._anim = None
        self._fine = False         # holding precise timers for an animation
        self._surface = None
        self.alive = True

    def draw(self, img, x=None, y=None, alpha=None):
        if not self.alive:
            return
        x = self.x if x is None else int(x)
        y = self.y if y is None else int(y)
        alpha = self.alpha if alpha is None else alpha
        w, h = img.size
        # Windows wants premultiplied BGRA: Pillow converts and reorders in one fast step
        data = img.convert("RGBa").tobytes("raw", "BGRa")
        screen = user32.GetDC(None)
        try:
            surf = self._surface
            if surf is None or surf[3] != (w, h):     # keep one drawing surface while the size stays
                self._free_surface()
                mem = gdi32.CreateCompatibleDC(screen)
                bmi = _BMIH(ctypes.sizeof(_BMIH), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
                bits = ctypes.c_void_p()
                bmp = gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
                old = gdi32.SelectObject(mem, bmp)
                surf = self._surface = (mem, bmp, bits, (w, h), old)
            mem, _, bits, _, _ = surf
            ctypes.memmove(bits, data, len(data))
            blend = _Blend(0, 0, max(0, min(255, int(alpha))), 1)
            user32.UpdateLayeredWindow(self.hwnd, screen, ctypes.byref(wintypes.POINT(x, y)),
                                       ctypes.byref(wintypes.SIZE(w, h)), mem,
                                       ctypes.byref(wintypes.POINT(0, 0)), 0, ctypes.byref(blend), 2)
        finally:
            user32.ReleaseDC(None, screen)
        self.x, self.y, self.alpha, self.size = x, y, alpha, (w, h)

    def _free_surface(self):
        surf, self._surface = self._surface, None
        if surf:
            mem, bmp, _, _, old = surf
            gdi32.SelectObject(mem, old)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(mem)

    def move(self, x, y, alpha):
        if not self.alive:
            return
        blend = _Blend(0, 0, max(0, min(255, int(alpha))), 1)
        user32.UpdateLayeredWindow(self.hwnd, None, ctypes.byref(wintypes.POINT(int(x), int(y))),
                                   None, None, None, 0, ctypes.byref(blend), 2)
        self.x, self.y, self.alpha = int(x), int(y), alpha

    def sync(self):
        """Tell Tk where the window really is, so it never moves it back."""
        if self.alive:
            w, h = self.size
            self.top.geometry(f"{w}x{h}+{self.x}+{self.y}")

    def animate(self, to, ms=170, done=None):
        """Ease position and opacity from where they are now to `to` = (x, y, alpha)."""
        if self._anim:
            self.top.after_cancel(self._anim)
            self._anim = None
        if not self._fine:
            self._fine = True
            fine_timers(True)
        frm = (self.x, self.y, self.alpha)
        start = time.perf_counter()

        def step():
            if not self.alive:
                return
            k = min(1.0, (time.perf_counter() - start) * 1000 / ms)
            e = 1 - (1 - k) ** 3
            self.move(*(a + (b - a) * e for a, b in zip(frm, to)))
            if k < 1:
                self._anim = self.top.after(8, step)
            else:
                self._anim = None
                self._release_fine()
                self.sync()
                if done:
                    done()

        step()

    def _release_fine(self):
        if self._fine:
            self._fine = False
            fine_timers(False)

    def destroy(self):
        self.alive = False
        self._release_fine()
        self._free_surface()
        try:
            self.top.destroy()
        except tk.TclError:
            pass


FONT_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
_FONT_FILES = {"regular": ["segoeui.ttf"], "semibold": ["seguisb.ttf", "segoeuib.ttf"],
               "icons": ["SegoeIcons.ttf", "segmdl2.ttf"]}
_fonts = {}
_sprites = {}
_sprites_lock = threading.Lock()


def ui_font(kind, px):
    key = (kind, int(px))
    if key not in _fonts:
        for name in _FONT_FILES[kind]:
            p = FONT_DIR / name
            if p.exists():
                _fonts[key] = ImageFont.truetype(str(p), max(6, int(px)))
                break
        else:
            _fonts[key] = ImageFont.load_default(size=max(6, int(px)))
    return _fonts[key]


def _cached(key, make):
    """Drawn once, then reused. When full, the least recently used pictures go (emptying it all
    at once made the next frames redraw everything: a visible stutter)."""
    with _sprites_lock:
        im = _sprites.pop(key, None)
    if im is None:
        im = make()              # (outside the lock: making one can ask for others)
    with _sprites_lock:
        while len(_sprites) >= 160:
            del _sprites[next(iter(_sprites))]
        _sprites[key] = im       # (dicts keep order: this marks it as just used)
    return im


def vgradient(w, h, top, bottom):
    """A picture fading from colour `top` to `bottom`, top to bottom."""
    col = Image.new("RGB", (1, 2))
    col.putpixel((0, 0), tuple(top[:3]))
    col.putpixel((0, 1), tuple(bottom[:3]))
    return col.resize((max(1, w), max(1, h)), Image.BILINEAR).convert("RGBA")


def _sky_part(rgb):
    """In a style with a sky (Aero), the panel colours become a gentle top-to-bottom fade."""
    sky = T.get("sky")
    return sky if sky and tuple(rgb[:3]) in (T["panel"], T["shade"]) else None


def tinted(rgb, alpha, mask):
    """A picture of one colour, shaped by `mask` (an "L" image), at most `alpha` opaque."""
    sky = _sky_part(rgb)
    im = vgradient(*mask.size, *sky) if sky else Image.new("RGBA", mask.size, (*rgb[:3], 0))
    im.putalpha(mask if alpha >= 255 else mask.point(lambda v: v * alpha // 255))
    return im


def _glossy(w, h, r, alpha, top, bottom):
    """A glassy highlight: a deep gradient with a white shine across its top half (Aero)."""
    shape = rrect(w, h, r, (255, 255, 255, 255)).getchannel("A")
    im = vgradient(w, h, top, bottom)
    im.putalpha(shape if alpha >= 255 else shape.point(lambda v: v * alpha // 255))
    # the shine: an inset rounded shape over the top half, white fading out downwards
    inset = max(1, round(min(w, h) * 0.07))
    sw_, sh_ = w - 2 * inset, max(2, int(h * 0.48))
    if sw_ > 4:
        sr = max(1.0, min(r - inset, sh_ / 2, sw_ / 2))
        smask = rrect(sw_, sh_, sr, (255, 255, 255, 255)).getchannel("A")
        fade = Image.linear_gradient("L").resize((sw_, sh_)).point(lambda v: int((255 - v) * 0.62 + 18))
        shine = Image.new("RGBA", (sw_, sh_), (255, 255, 255, 0))
        shine.putalpha(ImageChops.multiply(smask, fade))
        im.alpha_composite(shine, (inset, inset))
    # a soft light along the bottom edge, like light passing through glass
    glow = Image.new("RGBA", (w, h), (*top[:3], 0))
    g = Image.linear_gradient("L").resize((w, h)).point(lambda v: max(0, v - 150) * 80 // 105)
    glow.putalpha(ImageChops.multiply(shape, g))
    im.alpha_composite(glow)
    return im


def _rrect_direct(w, h, r, fill, outline, width):
    ss = 4     # drawn 4x larger, then scaled down: smooth edges
    big = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    ImageDraw.Draw(big).rounded_rectangle(
        (0, 0, w * ss - 1, h * ss - 1), radius=int(r * ss), fill=fill,
        outline=outline, width=int(width * ss) if outline else 0)
    return big.resize((w, h), Image.LANCZOS)


def rrect(w, h, r, fill, outline=None, width=1):
    """Anti-aliased rounded rectangle."""
    gloss, sky = T.get("gloss"), _sky_part(fill) if fill else None
    fa = fill[3] if fill and len(fill) > 3 else 255
    if gloss and fill and tuple(fill[:3]) == T["accent"] and fa >= 200:
        def fancy():
            im = _glossy(w, h, r, fa, *gloss)
            if outline:
                im.alpha_composite(rrect(w, h, r, (0, 0, 0, 0), outline, width))
            return im
        return _cached(("gloss", w, h, r, fill, outline, width, gloss), fancy)
    if sky:
        def fancy():
            shape = rrect(w, h, r, (255, 255, 255, 255)).getchannel("A")
            im = tinted(fill, fa, shape)
            if outline:
                im.alpha_composite(rrect(w, h, r, (0, 0, 0, 0), outline, width))
            return im
        return _cached(("sky", w, h, r, fill, outline, width, sky), fancy)

    def make():
        # Big shapes: only the corners are drawn finely. The straight edges and the middle are
        # the same all along, so they're stretched from one row / column: the same picture,
        # pixel for pixel, 25-90x faster (a large panel took up to 150 ms the first time).
        R = int(math.ceil(r)) + 3
        if w < 2 * R + 8 or h < 2 * R + 8 or w * h < 60000:
            return _rrect_direct(w, h, r, fill, outline, width)
        k = 2 * R + 1
        sm = _rrect_direct(k, k, r, fill, outline, width)
        out = Image.new("RGBA", (w, h), sm.getpixel((R, R)))
        for sx, sy, dx, dy in ((0, 0, 0, 0), (R + 1, 0, w - R, 0), (0, R + 1, 0, h - R),
                               (R + 1, R + 1, w - R, h - R)):
            out.paste(sm.crop((sx, sy, sx + R, sy + R)), (dx, dy))
        out.paste(sm.crop((R, 0, R + 1, R)).resize((w - 2 * R, R), Image.NEAREST), (R, 0))
        out.paste(sm.crop((R, R + 1, R + 1, k)).resize((w - 2 * R, R), Image.NEAREST), (R, h - R))
        out.paste(sm.crop((0, R, R, R + 1)).resize((R, h - 2 * R), Image.NEAREST), (0, R))
        out.paste(sm.crop((R + 1, R, k, R + 1)).resize((R, h - 2 * R), Image.NEAREST), (w - R, R))
        return out
    return _cached(("rrect", w, h, r, fill, outline, width), make)


def glow_sprite(dia):
    def make():
        pad = int(dia * 0.5)
        # (blurred over its own colour, see-through: over black its soft edge went grey on light styles)
        im = Image.new("RGBA", (dia + 2 * pad,) * 2, (*T["glow"], 0))
        ImageDraw.Draw(im).ellipse((pad, pad, pad + dia, pad + dia), fill=(*T["glow"], T["glow_a"]))
        return im.filter(ImageFilter.GaussianBlur(pad / 2.4))
    return _cached(("glow", dia, T["glow"], T["glow_a"]), make)


def echo_icon(size):
    """Echo's icon: a dot with two rings rippling out from it, on a dark rounded square."""
    ss = 8
    S = size * ss
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, S - 1, S - 1), radius=int(S * 0.24), fill=(20, 22, 29, 255))
    c = S / 2
    for radius, width, alpha in ((0.36, 0.05, 110), (0.25, 0.06, 225)):
        r = S * radius
        d.ellipse((c - r, c - r, c + r, c + r), outline=(255, 255, 255, alpha), width=int(S * width))
    r = S * 0.115
    d.ellipse((c - r, c - r, c + r, c + r), fill=(255, 255, 255, 255))
    return im.resize((size, size), Image.LANCZOS)


def _shadow_direct(w, h, r, blur, alpha):
    pad = blur * 3
    im = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
    im.alpha_composite(rrect(w, h, r, (0, 0, 0, alpha)), (pad, pad))
    return im.filter(ImageFilter.GaussianBlur(blur))


def shadow_sprite(w, h, r, blur, alpha):
    def make():
        # Blur a small copy, then stretch its middle: along a straight edge the shadow doesn't
        # change, so this is the same picture, pixel for pixel, at a fraction of the work.
        pad = blur * 3
        k = int(r) + 2 * pad + 4
        ws, hs = min(w, 2 * k + 1), min(h, 2 * k + 1)
        small = _shadow_direct(ws, hs, r, blur, alpha)
        if (ws, hs) == (w, h):
            return small
        W, H, (SW, SH) = w + 2 * pad, h + 2 * pad, small.size

        def spans(cut, s_len, d_len, stretch):
            if not stretch:
                return [(0, s_len, 0, d_len)]
            return [(0, cut, 0, cut), (cut, s_len - cut, cut, d_len - cut), (s_len - cut, s_len, d_len - cut, d_len)]
        out = Image.new("RGBA", (W, H))
        for sx0, sx1, dx0, dx1 in spans(k + pad, SW, W, ws < w):
            for sy0, sy1, dy0, dy1 in spans(k + pad, SH, H, hs < h):
                piece = small.crop((sx0, sy0, sx1, sy1))
                if piece.size != (dx1 - dx0, dy1 - dy0):
                    piece = piece.resize((dx1 - dx0, dy1 - dy0), Image.NEAREST)
                out.paste(piece, (dx0, dy0))
        return out
    return _cached(("shadow", w, h, r, blur, alpha), make)


def draw_centered(d, cx, cy, text, font, fill):
    """Center by the ink itself, so icon glyphs sit exactly in the middle of their circle."""
    x0, y0, x1, y1 = d.textbbox((0, 0), text, font=font, anchor="lt")
    d.text((cx - (x0 + x1) / 2, cy - (y0 + y1) / 2), text, font=font, fill=fill, anchor="lt")


def wrap_text(text, font, maxw, max_lines=3):
    """Word-wrap text to maxw pixels; the last allowed line gets an ellipsis if needed."""
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if font.getlength(trial) <= maxw or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines - 1] + [ellipsize(" ".join(lines[max_lines - 1:]), font, maxw)]
    return lines


def ellipsize(text, font, maxw):
    if font.getlength(text) <= maxw:
        return text
    while text and font.getlength(text + "\u2026") > maxw:
        text = text[:-1]
    return text.rstrip() + "\u2026"


WHITE = (255, 255, 255, 255)
INK = (14, 15, 20, 255)

# Menu styles: each one is a complete look for the menu, Settings, notices and the tray menu.
#   fg: text and thin lines     shade: the menu's backdrop      panel: notices and tray menu
#   card: preview frame, arrows tile: empty thumbnails          strip: empty trim timeline
#   accent: the highlight       on: text/icons on the highlight glow: the soft light behind it
THEMES = {
    "classic": dict(name="Classic", fg=(255, 255, 255), shade=(5, 6, 10), panel=(13, 14, 19),
                    card=(20, 21, 27), tile=(34, 36, 44), strip=(38, 40, 48),
                    accent=(255, 255, 255), on=(14, 15, 20), glow=(255, 255, 255), glow_a=105),
    "midnight": dict(name="Midnight", fg=(236, 243, 255), shade=(5, 10, 26), panel=(11, 17, 36),
                     card=(16, 24, 48), tile=(28, 40, 70), strip=(32, 45, 78),
                     accent=(150, 200, 255), on=(6, 14, 32), glow=(120, 180, 255), glow_a=120),
    "neon": dict(name="Neon", fg=(255, 255, 255), shade=(4, 3, 10), panel=(12, 9, 22),
                 card=(18, 13, 32), tile=(34, 26, 56), strip=(38, 30, 62),
                 accent=(255, 64, 170), on=(255, 255, 255), glow=(0, 225, 255), glow_a=140),
    "sunset": dict(name="Sunset", fg=(255, 244, 236), shade=(14, 7, 6), panel=(26, 15, 12),
                   card=(34, 20, 16), tile=(56, 36, 30), strip=(62, 40, 34),
                   accent=(255, 152, 72), on=(32, 14, 6), glow=(255, 120, 60), glow_a=125),
    "forest": dict(name="Forest", fg=(238, 255, 246), shade=(4, 12, 9), panel=(10, 22, 17),
                   card=(14, 30, 23), tile=(28, 50, 40), strip=(32, 56, 44),
                   accent=(120, 230, 170), on=(5, 24, 14), glow=(90, 220, 150), glow_a=115),
    "light": dict(name="Light", fg=(22, 24, 30), shade=(238, 240, 245), panel=(248, 249, 252),
                  card=(255, 255, 255), tile=(222, 225, 232), strip=(212, 216, 224),
                  accent=(24, 26, 34), on=(255, 255, 255), glow=(70, 80, 110), glow_a=70),
    # inspired by Frutiger Aero: sky-blue glass, glossy aqua buttons with a shine, bubbles
    "aero": dict(name="Aero", fg=(12, 42, 76), shade=(220, 241, 253), panel=(238, 249, 255),
                 card=(250, 253, 255), tile=(198, 229, 247), strip=(186, 221, 243),
                 accent=(28, 140, 224), on=(255, 255, 255), glow=(80, 200, 255), glow_a=135,
                 gloss=((120, 212, 255), (14, 100, 196)),          # the highlight: top / bottom
                 sky=((236, 250, 255), (188, 226, 248)),          # panels: top / bottom
                 bubbles=True),
    # the same glassy look at night: deep ocean-blue glass, glossy aqua, an aurora-green glow
    "aero_night": dict(name="Aero Night", fg=(226, 244, 255), shade=(9, 32, 58), panel=(13, 42, 74),
                       card=(18, 52, 90), tile=(28, 72, 114), strip=(32, 80, 124),
                       accent=(34, 160, 232), on=(255, 255, 255), glow=(70, 230, 205), glow_a=125,
                       gloss=((110, 214, 255), (8, 84, 168)),
                       sky=((24, 68, 110), (6, 22, 44)),
                       bubbles=True),
    # DORFic: Aero's dark, moody side. Dark glass, glossy highlights, faint tech lines
    "dorfic_forest": dict(name="Forest Glass", fg=(212, 238, 228), shade=(6, 20, 18), panel=(10, 30, 27),
                          card=(14, 38, 34), tile=(24, 56, 51), strip=(28, 62, 57),
                          accent=(30, 172, 136), on=(255, 255, 255), glow=(60, 226, 172), glow_a=120,
                          gloss=((112, 232, 192), (6, 104, 82)), sky=((20, 54, 49), (3, 13, 12)), lines=True),
    "dorfic_abyss": dict(name="Abyss", fg=(214, 240, 255), shade=(3, 8, 16), panel=(6, 14, 26),
                         card=(9, 20, 36), tile=(18, 36, 60), strip=(22, 42, 68),
                         accent=(0, 170, 230), on=(255, 255, 255), glow=(0, 210, 255), glow_a=130,
                         gloss=((110, 225, 255), (0, 86, 150)), sky=((12, 30, 52), (1, 4, 9)), lines=True),
    "dorfic_bio": dict(name="Bio", fg=(222, 246, 214), shade=(4, 12, 6), panel=(8, 20, 11),
                       card=(12, 28, 16), tile=(24, 48, 28), strip=(28, 54, 32),
                       accent=(110, 200, 30), on=(10, 26, 4), glow=(150, 255, 70), glow_a=120,
                       gloss=((196, 250, 110), (58, 140, 10)), sky=((18, 44, 24), (2, 8, 4)), bubbles=True),
    "dorfic_storm": dict(name="Storm", fg=(226, 232, 238), shade=(14, 17, 21), panel=(22, 26, 31),
                         card=(28, 33, 39), tile=(44, 50, 58), strip=(50, 57, 66),
                         accent=(150, 168, 186), on=(14, 18, 24), glow=(90, 200, 210), glow_a=110,
                         gloss=((236, 242, 248), (96, 112, 130)), sky=((44, 52, 62), (8, 10, 13)), lines=True),
    "dorfic_ember": dict(name="DORFic", fg=(240, 232, 224), shade=(12, 11, 10), panel=(20, 18, 17),
                         card=(28, 25, 23), tile=(46, 41, 37), strip=(52, 46, 41),
                         accent=(255, 102, 0), on=(255, 255, 255), glow=(255, 120, 30), glow_a=110,
                         gloss=((255, 176, 72), (200, 64, 0)), sky=((40, 34, 30), (6, 5, 5)), lines=True),
}
T = {}


def set_theme(key):
    """Switch every drawing to the menu style `key` (unknown names fall back to Classic)."""
    T.clear()
    T.update(THEMES.get(key) or THEMES["classic"])
    T["key"] = key if key in THEMES else "classic"


def fg(a=255):
    return (*T["fg"], a)


def acc(a=255):
    return (*T["accent"], a)


def on_acc(a=255):
    return (*T["on"], a)


def bgc(part, a=255):
    return (*T[part], a)


set_theme("classic")
RED = (255, 70, 70, 255)
GREEN = (80, 220, 120, 255)

ICON_CAMERA, ICON_HISTORY, ICON_RECORD = "\uE722", "\uE81C", "\uE7C8"
ICON_STOP, ICON_FOLDER, ICON_BACK = "\uE71A", "\uE838", "\uE72B"
ICON_PLAY, ICON_ERROR = "\uE768", "\uE783"


class Item:
    def __init__(self, icon, label, action, glyph=True, dim=False, color=None, sub="", kind="button", cap=None):
        self.icon, self.label, self.action = icon, label, action
        self.glyph, self.dim, self.color, self.sub = glyph, dim, color, sub
        self.kind, self.cap = kind, cap


class Press:
    """What was happening at the moment the hotkey was pressed."""

    def __init__(self, grab=True):
        self.t = time.time()
        self.prev_hwnd = user32.GetForegroundWindow()
        self.app_name = foreground_app_name(self.prev_hwnd)
        self.shot = None
        self.thumb = None
        self.shot_ready = threading.Event()
        if grab:  # a 4K screenshot is ~24 MB: only take one when it might be used
            threading.Thread(target=self._grab, daemon=True).start()
        else:
            self.shot_ready.set()

    def _grab(self):
        try:
            from PIL import ImageGrab
            img = ImageGrab.grab()
            w = 480
            self.thumb = img.resize((w, max(1, round(w * img.height / img.width))),
                                    Image.BILINEAR, reducing_gap=3.0)
            self.shot = img
        except Exception:
            log.exception("screenshot grab failed")
        finally:
            self.shot_ready.set()

    def take_shot(self):
        """Hand over the full screenshot and drop our reference so its memory is freed."""
        self.shot_ready.wait(5)
        img, self.shot = self.shot, None
        return img


ICON_GEAR, ICON_TRIM = "", ""
ICON_SAVE, ICON_REPLACE = "\uE74E", "\uE8AB"
ICON_DELETE, ICON_CLOSE = "", ""
AMBER = (255, 190, 90, 255)
WAITING = (150, 152, 165, 255)


def premul_bgra(img):
    """RGBA Pillow image -> premultiplied BGRA numpy array (what layered windows want)."""
    import numpy as np
    data = img.convert("RGBa").tobytes("raw", "BGRa")
    return np.frombuffer(data, np.uint8).reshape(img.height, img.width, 4).copy()


def capture_name(cap):
    """'Desktop 2026-11-25 05-41-15 (trimmed)' -> ('Desktop (trimmed)', datetime)."""
    # NVIDIA's names: "Onimusha  Warlords 2026.09.29 - 09.45.14.03.DVR",
    #                 "AION 2 Screenshot 2026.10.07 - 20.10.32.74"
    nv = re.match(r"^(.*?)(?: Screenshot)? (\d{4})\.(\d{2})\.(\d{2}) - (\d{2})\.(\d{2})\.(\d{2})[.\d]*(?:\.DVR)?$",
                  cap.path.stem)
    if nv:
        try:
            when = datetime.datetime(*(int(x) for x in nv.groups()[1:7]))
        except ValueError:
            when = datetime.datetime.fromtimestamp(cap.mtime)
        return re.sub(r"\s+", " ", nv[1]).strip(), when
    m = re.match(r"^(.*?) (\d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2})(.*)$", cap.path.stem)
    if not m:
        return cap.path.stem, datetime.datetime.fromtimestamp(cap.mtime)
    try:
        when = datetime.datetime.strptime(m[2], "%Y-%m-%d %H-%M-%S")
    except ValueError:
        when = datetime.datetime.fromtimestamp(cap.mtime)
    rest = re.sub(r"^ \(\d+\)", "", m[3])   # " (2)": a second save in the same second
    return (m[1] + rest).strip(), when


def friendly_when(when):
    today = datetime.date.today()
    t = when.strftime("%I:%M %p").lstrip("0")
    if when.date() == today:
        return f"Today {t}"
    if (today - when.date()).days == 1:
        return f"Yesterday {t}"
    return when.strftime("%b %d").replace(" 0", " ") + f", {t}"


def tstamp(t):
    m, s = divmod(max(0.0, t), 60)
    return f"{int(m)}:{s:04.1f}"


class PreviewCard:
    """The big preview in the middle of the screen. Video frames are copied straight into a
    bitmap that stays alive, so playback is smooth without redrawing the whole window."""

    def __init__(self, app, vw, vh, cx, bottom):
        import numpy as np
        self.np = np
        s = app.scale
        self.vw, self.vh = vw, vh
        pad, r = int(10 * s), int(20 * s)
        blur = max(2, int(14 * s))
        m = blur * 3
        self.W, self.H = vw + 2 * pad + 2 * m, vh + 2 * pad + 2 * m
        self.x, self.y = int(cx - self.W / 2), int(bottom - self.H)
        self.vx, self.vy = m + pad, m + pad
        self.win = LayeredWindow(app.root, activate=False, shareable=True)

        chrome = Image.new("RGBA", (self.W, self.H), (0, 0, 0, 0))
        cw, ch = vw + 2 * pad, vh + 2 * pad
        chrome.alpha_composite(shadow_sprite(cw, ch, r, blur, 170), (0, int(8 * s)))
        chrome.alpha_composite(rrect(cw, ch, r, bgc("card"), fg(34), max(1, round(s))), (m, m))

        self.screen = user32.GetDC(None)
        self.mem = gdi32.CreateCompatibleDC(self.screen)
        bmi = _BMIH(ctypes.sizeof(_BMIH), self.W, -self.H, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        self.bmp = gdi32.CreateDIBSection(self.mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        self.old = gdi32.SelectObject(self.mem, self.bmp)
        buf = (ctypes.c_ubyte * (self.W * self.H * 4)).from_address(bits.value)
        self.arr = np.ctypeslib.as_array(buf).reshape(self.H, self.W, 4)
        self.arr[:] = premul_bgra(chrome)
        self.under = self.arr[self.vy:self.vy + vh, self.vx:self.vx + vw].copy()
        # rounded corners for the video itself
        vr = int(12 * s)
        mask = np.asarray(rrect(vw, vh, vr, WHITE).getchannel("A")).astype(np.uint16)[..., None]
        self.corners = [(sl_y, sl_x, mask[sl_y, sl_x]) for sl_y, sl_x in (
            (slice(0, vr), slice(0, vr)), (slice(0, vr), slice(vw - vr, vw)),
            (slice(vh - vr, vh), slice(0, vr)), (slice(vh - vr, vh), slice(vw - vr, vw)))]
        self.alpha = 0
        self.alive = True
        self.base = np.zeros((vh, vw, 4), np.uint8)  # the frame without controls on top
        self.ov = None                                 # (premultiplied BGRA, x, y) drawn over it
        self.put(None)
        self.win.x, self.win.y, self.win.size = self.x, self.y, (self.W, self.H)
        self.present(0)
        self.win.sync()

    def put(self, frame):
        """Show one BGRA frame (bytes or array of vw*vh*4); None shows black."""
        if not self.alive:
            return
        np = self.np
        if frame is None:
            self.base[:] = (0, 0, 0, 255)
        else:
            self.base[:] = np.frombuffer(frame, np.uint8).reshape(self.vh, self.vw, 4) if isinstance(frame, (bytes, bytearray)) else frame
            self.base[..., 3] = 255
        self.refresh()

    def set_overlay(self, ov):
        self.ov = ov

    def refresh(self):
        """Redraw the current frame with the controls (if any) on top."""
        if not self.alive:
            return
        np = self.np
        v = self.arr[self.vy:self.vy + self.vh, self.vx:self.vx + self.vw]
        v[:] = self.base
        if self.ov is not None:
            arr, ox, oy = self.ov
            h, w = arr.shape[:2]
            region = v[oy:oy + h, ox:ox + w]
            a = arr[..., 3:4].astype(np.uint16)
            region[..., :3] = (arr[..., :3] + (region[..., :3].astype(np.uint16) * (255 - a)) // 255).astype(np.uint8)
        for sy, sx, mk in self.corners:
            v[sy, sx] = ((v[sy, sx].astype(np.uint16) * mk + self.under[sy, sx].astype(np.uint16) * (255 - mk)) // 255).astype(np.uint8)
        self.present()

    def put_image(self, img):
        """Show a still picture, letterboxed to fit."""
        canvas = Image.new("RGB", (self.vw, self.vh), (0, 0, 0))
        fit = ImageOps.contain(img.convert("RGB"), (self.vw, self.vh), Image.LANCZOS)
        canvas.paste(fit, ((self.vw - fit.width) // 2, (self.vh - fit.height) // 2))
        a = self.np.asarray(canvas.convert("RGBA"))[..., [2, 1, 0, 3]]
        self.put(self.np.ascontiguousarray(a))

    def present(self, alpha=None):
        if not self.alive:
            return
        if alpha is not None:
            self.alpha = alpha
        blend = _Blend(0, 0, max(0, min(255, int(self.alpha))), 1)
        user32.UpdateLayeredWindow(self.win.hwnd, self.screen, ctypes.byref(wintypes.POINT(self.x, self.y)),
                                   ctypes.byref(wintypes.SIZE(self.W, self.H)), self.mem,
                                   ctypes.byref(wintypes.POINT(0, 0)), 0, ctypes.byref(blend), 2)

    def fade(self, to, ms=160, done=None):
        frm, start = self.alpha, time.perf_counter()

        def step():
            if not self.alive:
                return
            k = min(1.0, (time.perf_counter() - start) * 1000 / ms)
            self.present(frm + (to - frm) * (1 - (1 - k) ** 3))
            if k < 1:
                self.win.top.after(10, step)
            elif done:
                done()

        step()

    def destroy(self):
        if not self.alive:
            return
        self.alive = False
        gdi32.SelectObject(self.mem, self.old)
        gdi32.DeleteObject(self.bmp)
        gdi32.DeleteDC(self.mem)
        user32.ReleaseDC(None, self.screen)
        self.arr = self.under = None
        self.win.destroy()


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------
# lowest to highest, so the right arrow raises the quality (like every other setting)
QUALITY = [(28, "Smaller files", 25), (23, "Balanced", 50), (20, "High", 80), (17, "Highest", 100)]
QUALITY_SAYS = {28: "good detail, smallest files", 23: "sharp, medium-size files",
                20: "very sharp, bigger files", 17: "the most detail, biggest files"}
RESTART_KEYS = {"buffer_minutes", "quality", "max_bitrate_mbps", "fps", "record_audio", "monitor", "resolution",
                "record_mic", "mic_volume", "mic_device"}
HOTKEY_KEYS = {"menu_hotkey", "quick_clip_hotkey", "screenshot_hotkey"}


class SettingRow:
    def __init__(self, key, label, kind, help, options=None, restart=False, optional=False,
                 icon="", group=""):
        self.key, self.label, self.kind, self.help = key, label, kind, help
        self.options, self.restart, self.optional = options, restart, optional
        self.icon, self.group = icon, group


_mic_list = None          # names of the microphones, once read
_mic_busy = threading.Lock()


def refresh_mic_names(done=None):
    """Read the microphone list on a background thread. (Loading the sound library takes a
    moment, and it sets up Windows COM in a way that broke the folder picker on the UI thread.)
    `done(changed)` is called on that thread when finished."""
    def work():
        global _mic_list
        with _mic_busy:     # one at a time; a second request waits and reads the list again
            try:
                import echo_audio
                __import__("soundcard")   # load it before joining COM: it objects otherwise
                ctypes.windll.ole32.CoInitializeEx(None, 0)   # this thread needs COM to ask Windows
                names = echo_audio.microphone_names()
                if not names and _mic_list:   # reading failed: keep the list we had
                    names = _mic_list
                changed, _mic_list = names != _mic_list, names
            except Exception:
                log.exception("could not list microphones")
                changed = False
        if done:
            done(changed)
    threading.Thread(target=work, daemon=True, name="mic-list").start()


def _mic_names(cfg=None):
    names = list(_mic_list or [])
    cur = (cfg or {}).get("mic_device", "")
    if cur and cur not in names:   # not read yet (or unplugged): still show the one you picked
        names.append(cur)
    return names


def _resolution_options(cfg):
    """Sizes up to the screen's own, smallest first (so the right arrow goes up)."""
    _, (sw, sh) = recording_size(dict(cfg, resolution=0))
    opts = [(r, f"{r}p") for r in RESOLUTIONS if r < sh]
    return opts + [(0, f"{resolution_name(sw, sh)} (full)")]


def setting_rows(cfg):
    n_screens = max(1, user32.GetSystemMetrics(80))  # SM_CMONITORS
    quick = say_length(int(cfg.get("quick_clip_seconds", 60))).replace("1 minute", "minute")
    keys, save, video, sound, look, system = "Shortcuts", "Saving", "Video", "Sound", "Look", "System"
    return [
        SettingRow("menu_hotkey", "Open the Echo menu", "hotkey", "The shortcut that opens this menu.",
                   icon="", group=keys),
        SettingRow("quick_clip_hotkey", f"Save the last {quick} instantly", "hotkey",
                   "Saves a clip without opening the menu. Press Delete to turn it off.", optional=True,
                   icon="", group=keys),
        SettingRow("screenshot_hotkey", "Take a screenshot instantly", "hotkey",
                   "Takes a screenshot without opening the menu. Press Delete to turn it off.", optional=True,
                   icon="", group=keys),
        SettingRow("videos_folder", "Save captures to", "folder",
                   "Where videos and screenshots are saved.",
                   icon="", group=save),
        SettingRow("per_game_folders", "A folder for each game", "toggle",
                   "Each game gets its own folder, named after the game. "
                   "If that game already has a folder here, Echo adds to it.",
                   icon="\uE8B7", group=save),
        SettingRow("capture_mode", "Capture in the background", "choice",
                   "Only while gaming: Echo keeps recent gameplay only while a game is in front, and nothing "
                   "while you're on the desktop or in a browser. Wrong guess? Use the tray menu to change it "
                   "for an app.", [("games", "Only while gaming"), ("always", "Always")],
                   icon="\uE7FC", group=save),
        SettingRow("buffer_minutes", "Keep in the background", "choice",
                   "How far back Save recent gameplay can reach.",
                   [(5, "Last 5 minutes"), (10, "Last 10 minutes"), (15, "Last 15 minutes"),
                    (30, "Last 30 minutes")], restart=True, icon="", group=save),
        SettingRow("quality", "Video quality", "choice", "How much detail videos keep.",
                   [(q, label) for q, label, _ in QUALITY], restart=True, icon="", group=video),
        SettingRow("resolution", "Resolution", "choice",
                   "Smaller sizes make smaller files that are easier to share.",
                   _resolution_options(cfg), restart=True, icon="\uE740", group=video),
        SettingRow("fps", "Frame rate", "choice", "60 fps is smoother; 30 fps makes smaller files.",
                   [(30, "30 fps"), (60, "60 fps")], restart=True, icon="", group=video),
        SettingRow("monitor", "Screen to record", "choice", "Which screen Echo records.",
                   [(i, f"Screen {i + 1}") for i in range(n_screens)], restart=True, icon="", group=video),
        SettingRow("record_audio", "Record game sound", "toggle",
                   "The game and everything you hear, including friends in voice chat, from any "
                   "speakers or headset.", restart=True, icon="\uE7FC", group=sound),
        SettingRow("record_mic", "Record my microphone", "toggle",
                   "Your own voice. Pick the mic below; the meter shows if it hears you.",
                   restart=True, icon="\uE720", group=sound),
        SettingRow("mic_device", "Microphone", "choice",
                   "Which mic to record. Talk and watch the level bar: it moves when this mic hears you.",
                   [("", "Windows default")] + [(n, n) for n in _mic_names(cfg)], restart=True,
                   icon="", group=sound),
        SettingRow("mic_volume", "Microphone volume", "choice",
                   "How loud your own voice is in clips.",
                   [(0.5, "Quiet"), (1.0, "Normal"), (1.5, "Loud"), (2.0, "Louder")], restart=True,
                   icon="", group=sound),
        SettingRow("menu_style", "Menu style", "choice",
                   "How Echo's menu, Settings, notices and tray menu look. Each style sets the "
                   "background, text, highlight and glow together.",
                   [(k, t["name"]) for k, t in THEMES.items()], icon="", group=look),
        SettingRow("autostart", "Start Echo with Windows", "toggle", "Echo starts quietly when you sign in.",
                   icon="", group=system),
        SettingRow("check_updates", "Check for updates daily", "toggle",
                   "Once a day Echo checks for a newer version and shows a notice. Click it to see what's new and update; "
                   "your settings and captures are kept.", icon="\uE895", group=system),
        SettingRow("update_now", "Check for updates", "button",
                   "Look for a newer Echo now. If there is one, you'll see what's new and can update.",
                   ("Check now", "tray_check_updates"), icon="\uE896", group=system),
        SettingRow("whats_new", "What's new", "button",
                   f"What changed in your version, Echo {APP_VERSION}.",
                   ("Show", "tray_whats_new"), icon="\uE946", group=system),
        SettingRow("report_bug", "Report a bug", "button",
                   "Something not working right? Tell us on GitHub (needs a free GitHub account).",
                   ("Report", "report_bug"), icon="\uEBE8", group=system),
        SettingRow("save_report", "Save a report", "button",
                   "Makes one file with your PC parts, Echo's settings and logs, to send to whoever is helping "
                   "you. Nothing is sent by itself.", ("Save", "save_report"), icon="\uE9F9", group=system),
    ]


# ----------------------------------------------------------------------------
# The Create menu
# ----------------------------------------------------------------------------
class Overlay:
    MODES_WITH_ROW = ("main", "clips", "viewer", "confirm", "trimsave")

    def __init__(self, app, press):
        self.app, self.press = app, press
        s = self.s = app.scale
        self.closing = False
        self.keep_shot = False
        self.modal = False
        self.opened_at = time.monotonic()
        self.capturing_key = None
        root = app.root
        self.W, self.sh = root.winfo_screenwidth(), root.winfo_screenheight()
        self.H = int(408 * s)
        self.y0 = self.sh - self.H
        self.drop = int(44 * s)
        self.bg = self._background()
        self.win = LayeredWindow(root, activate=True, shareable=True)
        top = self.top = self.win.top

        keys = {"<Left>": "left", "<Right>": "right", "<a>": "left", "<d>": "right",
                "<Up>": "up", "<Down>": "down", "<w>": "up", "<s>": "down",
                "<Tab>": "tab", "<Shift-Tab>": "btab",
                "<Prior>": "btab", "<Next>": "tab",
                "<Return>": "enter", "<space>": "space", "<KP_Enter>": "enter",
                "<Escape>": "back", "<BackSpace>": "back", "<Delete>": "delete"}
        for seq, name in keys.items():
            top.bind(seq, lambda e, n=name: self.key(n) or ("break" if n in ("tab", "btab") else None))
        for n in range(1, 10):
            top.bind(str(n), lambda e, i=n - 1: self.key(f"num{i}"))
        top.bind("<Motion>", self._mouse_move)
        top.bind("<MouseWheel>", lambda e: self._settings_wheel(e) if self.mode == "settings" else None)
        top.bind("<Button-1>", self._mouse_down)
        top.bind("<B1-Motion>", self._mouse_drag)
        top.bind("<FocusOut>", lambda e: top.after(200, self._check_focus))

        self.hits = []
        self.items = []
        self.sel = 0
        self.title = ""
        self.cap = None
        self.card = None
        self.player = None
        self.scard = None
        self.strip = {}
        self._thumbs = {}
        self._tick_id = None
        self._debounce = None
        self._fid = -1
        self.still = False
        self.trim_paused = False
        self.enter_main(redraw=False)
        self.win.draw(self.render(), 0, self.y0 + self.drop, 0)
        self.win.sync()
        force_foreground(self.win.hwnd)
        top.focus_force()
        self.win.animate((0, self.y0, 255), 200)

    # -- background and shared drawing -------------------------------------------
    def _background(self):
        sky = T.get("sky")
        col = Image.new("RGBA", (1, self.H))
        for y in range(self.H):
            k = min(1.0, y / (self.H * 0.2))
            k = k * k * (3 - 2 * k)
            rgb = T["shade"]
            if sky:          # Aero: bright sky at the top fading to a deeper blue
                f = y / max(1, self.H - 1)
                rgb = tuple(int(a + (b - a) * f) for a, b in zip(sky[0], sky[1]))
            col.putpixel((0, y), (*rgb, int(255 * k)))   # solid below the fade (252 let pages show through)
        img = col.resize((self.W, self.H), Image.NEAREST)
        if T.get("bubbles"):
            img.alpha_composite(self._bubbles())
        if T.get("lines"):
            img.alpha_composite(self._lines())
        return img

    def _lines(self):
        """Faint angled lines, like the edges of glass panes, one glowing in the accent colour
        (DORFic). Drawn once per screen size and style, then reused."""
        return _cached(("lines", self.W, self.H, self.s, T["key"]), self._make_lines)

    def _make_lines(self):
        s, W, H = self.s, self.W, self.H
        layer = Image.new("RGBA", (W, H), (*T["fg"], 0))
        y0, y1 = int(H * 0.18), H
        dx = int((y1 - y0) * 0.55)
        ss = 2                                 # each line drawn 2x in its own small box: smooth, quick
        fade = Image.linear_gradient("L").resize((1, y1 - y0)).resize((dx + 8, y1 - y0))  # fades in downward
        lines = [(x, (*T["fg"], a), 1.2) for x, a in ((0.70, 22), (0.76, 14), (0.83, 26), (0.90, 12),
                                                      (0.05, 14), (0.11, 20))]
        lines.append((0.795, (*T["glow"], 120), 2.4))      # the one line in the accent colour
        for fx, col, wid in lines:
            bw_, bh_ = (dx + 8) * ss, (y1 - y0) * ss
            box = Image.new("RGBA", (bw_, bh_), (*col[:3], 0))
            ImageDraw.Draw(box).line((4 * ss, bh_, 4 * ss + dx * ss, 0), fill=col,
                                     width=max(1, round(wid * s * ss)))
            box = box.reduce(ss)            # (each pixel the average of its 2x2: smooth, and quick)
            box.putalpha(ImageChops.multiply(box.getchannel("A"), fade))
            paste_clipped(layer, box, int(W * fx) - 4, y0)
        return layer

    def _bubbles(self):
        """A few soft, glassy bubbles drifting up the sides of the menu (Aero)."""
        s, W, H = self.s, self.W, self.H
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        rnd = random.Random(11)          # the same bubbles every time
        spots = [(rnd.uniform(0.02, 0.2), rnd.uniform(0.3, 0.95)) for _ in range(6)] +                 [(rnd.uniform(0.8, 0.98), rnd.uniform(0.3, 0.95)) for _ in range(6)]
        for fx, fy in spots:
            r = int(rnd.uniform(14, 60) * s)
            cx, cy = int(W * fx), int(H * fy)
            d = 2 * r
            b = Image.new("RGBA", (d, d), (255, 255, 255, 0))
            bd = ImageDraw.Draw(b)
            bd.ellipse((0, 0, d - 1, d - 1), fill=(255, 255, 255, 22), outline=(255, 255, 255, 90),
                       width=max(1, round(1.5 * s)))
            hr = max(2, r // 3)          # the bright reflection near the top left
            hx, hy = int(r * 0.55), int(r * 0.45)
            bd.ellipse((hx - hr, hy - hr // 2, hx + hr, hy + hr // 2), fill=(255, 255, 255, 120))
            b = b.filter(ImageFilter.GaussianBlur(max(0.6, 0.8 * s)))
            paste_clipped(layer, b, cx - r, cy - r)
        return layer

    def render(self):
        img = self.bg.copy()
        d = BlendDraw(img)
        self.hits = []
        if self.mode in self.MODES_WITH_ROW:
            self.draw_row(img, d)
        elif self.mode == "trim":
            self.draw_timeline(img, d)
        elif self.mode == "settings":
            self.draw_settings_panel(img, d)
        by = self.H - int(30 * self.s)
        self._status(d, img, by)
        self._hints(d, img, by)
        return img

    def redraw(self):
        """Ask for the menu to be redrawn; a burst of requests becomes one redraw."""
        if not self.closing and not getattr(self, "_redraw_pending", None):
            self._redraw_pending = self.top.after_idle(self._redraw_now)

    def _redraw_now(self):
        self._redraw_pending = None
        if not self.closing:
            self.win.draw(self.render())
            self._nav_sync()

    def _title(self, d, x, text, size=30):
        d.text((x, int(112 * self.s)), text, font=ui_font("semibold", size * self.s),
               fill=fg(245), anchor="ls")

    def _status(self, d, img, y):
        s = self.s
        x = int(60 * s)
        f = ui_font("regular", 16 * s)
        if self.mode == "settings":
            text, color = "Changes are saved when you leave Settings", None
        elif self.cap is not None and self.mode not in ("main", "clips"):
            c = self.cap
            name, when = capture_name(c)
            mb = getattr(c, "_mb", None)
            if mb is None:          # read once per capture, not on every redraw
                try:
                    mb = c.path.stat().st_size / 2 ** 20
                except OSError:
                    mb = 0
                c._mb = mb
            kind = f"Video  ·  {clock(c.dur)}" if c.kind == "video" else "Screenshot"
            text, color = f"{kind}    ·    {c.size[0]}×{c.size[1]}    ·    {mb:,.1f} MB    ·    {friendly_when(when)}", None
            if self.mode == "viewer":
                pos = self._position()
                if pos:
                    text = f"{pos}    ·    " + text
        else:
            rec = self.app.recorder.rec_start
            if rec:
                color, text = RED, f"Recording  {clock(time.time() - rec)}"
            elif not self.app.capturing:
                color, text = WAITING, "Waiting for a game: capture starts when you play"
            else:
                avail = self.app.recorder.buffered_seconds(self.press.t)
                color, text = GREEN, f"Saving the last {clock(avail)} in the background"
            text += f"    ·    {self.press.app_name}"
        if color:
            dot = int(10 * s)
            img.alpha_composite(rrect(dot, dot, dot / 2, color), (x, y - dot // 2))
            x += dot + int(12 * s)
        d.text((x, y), text, font=f, fill=fg(150), anchor="lm")

    def _hints(self, d, img, y):
        s = self.s
        x = self.W - int(60 * s)
        hints = {
            "main": [("← →", "Move"), ("Enter", "Select"), ("Esc", "Close")],
            "trim": [("Space", "Play" if self.trim_paused else "Pause"), ("← →", "1 second"),
                     ("↑ ↓", "Start / End"), ("Enter", "Save"), ("Esc", "Cancel")],
            "settings": [("Tab", "Next tab"), ("↑ ↓", "Move"), ("← →", "Change"), ("Enter", "Edit"),
                         ("Esc", "Done")],
            "viewer": [("Space", "Pause"), ("↑ ↓", "Newer / Older"), ("← →", "Move"),
                       ("Enter", "Select"), ("Esc", "Back")],
        }.get(self.mode, [("← →", "Move"), ("Enter", "Select"), ("Esc", "Back")])
        kf, lf = ui_font("semibold", 14 * s), ui_font("regular", 16 * s)
        kh = int(30 * s)
        for key, label in reversed(hints):
            x -= int(lf.getlength(label))
            d.text((x, y), label, font=lf, fill=fg(165), anchor="lm")
            kw = int(kf.getlength(key)) + int(22 * s)
            x -= kw + int(10 * s)
            img.alpha_composite(rrect(kw, kh, 7 * s, fg(22), fg(95),
                                      max(1, round(1.2 * s))), (x, y - kh // 2))
            draw_centered(d, x + kw / 2, y, key, kf, fg(230))
            x -= int(34 * s)

    # -- the row of buttons and thumbnails ------------------------------------------
    TW, TH, TGAP, GAP = 200, 112, 18, 170

    def max_thumbs(self, n_buttons):
        s = self.s
        free = (self.W - 2 * 60 * s - 150 * s - (n_buttons - 1) * self.GAP * s - 240 * s)
        return int(max(0, min(5, free // ((self.TW + self.TGAP) * s))))

    def draw_row(self, img, d):
        s = self.s
        cy = int(196 * s)
        margin = int(60 * s)
        tw, th, tgap, gap = int(self.TW * s), int(self.TH * s), int(self.TGAP * s), int(self.GAP * s)
        idx_t = [i for i, it in enumerate(self.items) if it.kind == "thumb"]
        idx_b = [i for i, it in enumerate(self.items) if it.kind == "button"]
        idx_g = [i for i, it in enumerate(self.items) if it.kind == "gear"]
        xs = {}
        x = margin
        for i in idx_t:
            xs[i] = x + tw // 2
            x += tw + tgap
        width = (len(idx_b) - 1) * gap
        center = self.W // 2  # the Create buttons always sit in the middle
        if idx_g:
            center = min(center, self.W - margin - int(200 * s) - width // 2)
        for k, i in enumerate(idx_b):
            xs[i] = center - width // 2 + k * gap
        for i in idx_g:
            xs[i] = self.W - margin - int(56 * s)

        if idx_t:
            self._title(d, margin, "Latest", 24)
        if idx_b:
            self._title(d, xs[idx_b[0]] - int(60 * s), self.title)
        if self.mode == "main" and not idx_t:
            d.text((margin, cy), "Your captures will show up here", font=ui_font("regular", 16 * s),
                   fill=fg(90), anchor="lm")

        for i, it in enumerate(self.items):
            on = i == self.sel
            if it.kind == "thumb":
                self._draw_thumb(img, d, it.cap, xs[i], cy, tw, th, on)
                reach_x, reach_y = tw // 2 + int(8 * s), th // 2 + int(8 * s)
            else:
                dia = int((120 if on else 100) * s) if it.kind == "button" else int((96 if on else 80) * s)
                self._draw_button(img, d, it, xs[i], cy, dia, on)
                reach_x = reach_y = dia // 2 + int(22 * s)
            self.hits.append((xs[i] - reach_x, cy - reach_y, xs[i] + reach_x, cy + reach_y))

        if self.items:
            it = self.items[self.sel]
            label, sub = it.label, it.sub
            if it.kind == "thumb":
                name, when = capture_name(it.cap)
                label = name
                sub = friendly_when(when) + (f"  ·  {clock(it.cap.dur)}" if it.cap.kind == "video" and it.cap.dur else
                                             "  ·  Screenshot" if it.cap.kind == "image" else "")
            lf = ui_font("semibold", 22 * s)
            half = max(lf.getlength(label), ui_font("regular", 17 * s).getlength(sub or "")) / 2
            cx = min(max(xs[self.sel], margin + half), self.W - margin - half)
            d.text((cx, cy + int(102 * s)), label, font=lf, fill=fg(), anchor="ms")
            if sub:
                d.text((cx, cy + int(132 * s)), sub, font=ui_font("regular", 17 * s),
                       fill=fg(150), anchor="ms")

    def _draw_button(self, img, d, it, cx, cy, dia, on):
        s = self.s
        if on:
            g = glow_sprite(dia)
            img.alpha_composite(g, (cx - g.width // 2, cy - g.height // 2))
            disc = rrect(dia, dia, dia / 2, acc())
        else:
            disc = rrect(dia, dia, dia / 2, fg(16 if it.dim else 28),
                         fg(34 if it.dim else 52), max(1, round(1.5 * s)))
        img.alpha_composite(disc, (cx - dia // 2, cy - dia // 2))
        col = it.color or (on_acc() if on else fg(105 if it.dim else 235))
        big = dia / (120 * s)
        font = ui_font("icons", 44 * s * big) if it.glyph else ui_font("semibold", 31 * s * big)
        draw_centered(d, cx, cy, it.icon, font, col)

    def _thumb_card(self, cap, tw, th):
        key = (cap.path, cap.mtime, id(cap.thumb), cap.dur, tw)
        card = self._thumbs.get(key)
        if card is None:
            s = self.s
            if cap.thumb is not None:
                card = ImageOps.fit(cap.thumb, (tw, th), Image.LANCZOS).convert("RGBA")
            else:
                card = Image.new("RGBA", (tw, th), bgc("tile"))
                draw_centered(ImageDraw.Draw(card), tw / 2, th / 2, ICON_PLAY if cap.kind == "video" else ICON_CAMERA,
                              ui_font("icons", 26 * s), fg(90))
            d = BlendDraw(card)
            f = ui_font("semibold", 12.5 * s)
            text = clock(cap.dur) if cap.kind == "video" and cap.dur else ""
            glyph = ICON_PLAY if cap.kind == "video" else ICON_CAMERA
            gw = int(14 * s)
            bw = int(16 * s) + gw + (int(f.getlength(text)) + int(6 * s) if text else 0)
            bh = int(24 * s)
            bx, by = tw - bw - int(8 * s), th - bh - int(8 * s)
            card.alpha_composite(rrect(bw, bh, bh / 2, (0, 0, 0, 170)), (bx, by))
            draw_centered(d, bx + int(8 * s) + gw / 2, by + bh / 2, glyph, ui_font("icons", 11 * s), WHITE)
            if text:
                d.text((bx + int(8 * s) + gw + int(6 * s), by + bh / 2), text, font=f, fill=WHITE, anchor="lm")
            card.putalpha(ImageChops.multiply(card.getchannel("A"), rrect(tw, th, 12 * s, WHITE).getchannel("A")))
            if len(self._thumbs) > 24:
                self._thumbs.clear()
            self._thumbs[key] = card
        return card

    def _draw_thumb(self, img, d, cap, cx, cy, tw, th, on):
        s = self.s
        card = self._thumb_card(cap, tw, th)
        if on:
            w2, h2 = int(tw * 1.08), int(th * 1.08)
            g = glow_sprite(h2)
            img.alpha_composite(g.resize((g.width + (w2 - h2), g.height)), (cx - (g.width + w2 - h2) // 2, cy - g.height // 2))
            o = int(4 * s)
            img.alpha_composite(rrect(w2 + 2 * o, h2 + 2 * o, 16 * s, (0, 0, 0, 0), acc(), max(2, round(3 * s))),
                                (cx - w2 // 2 - o, cy - h2 // 2 - o))
            img.alpha_composite(card.resize((w2, h2), Image.LANCZOS), (cx - w2 // 2, cy - h2 // 2))
        else:
            img.alpha_composite(card, (cx - tw // 2, cy - th // 2))
            img.alpha_composite(rrect(tw, th, 12 * s, (0, 0, 0, 80)), (cx - tw // 2, cy - th // 2))

    # -- modes -------------------------------------------------------------------
    def _main_buttons(self):
        rec = self.app.recorder.rec_start
        avail = self.app.recorder.buffered_seconds(self.press.t)
        record = (Item(ICON_STOP, "Stop recording", self.do_record, color=RED,
                       sub=f"{clock(time.time() - rec)} recorded")
                  if rec else Item(ICON_RECORD, "Start new recording", self.do_record, color=RED))
        return [
            Item(ICON_CAMERA, "Take screenshot", self.do_screenshot),
            Item(ICON_HISTORY, "Save recent gameplay", self.enter_clips,
                 sub=f"Up to {clock(avail)} available" if self.app.capturing else "Starts when you play a game"),
            record,
            Item(ICON_FOLDER, "Open captures", self.do_folder, sub="Videos › Echo"),
        ]

    def enter_main(self, select=None, redraw=True):
        self.mode, self.title, self.cap = "main", "Create", None
        self._nav_caps = None  # the capture list is read again next time a preview opens
        self._nav_destroy()
        buttons = self._main_buttons()
        caps = self.app.gallery.recent(1)[:1] if self.max_thumbs(len(buttons)) else []
        thumbs = [Item(None, "", lambda c=c: self.enter_viewer(c), kind="thumb", cap=c) for c in caps]
        gear = Item(ICON_GEAR, "Settings", self.enter_settings, kind="gear", sub="Shortcuts, folders and quality")
        self.items = thumbs + buttons + [gear]
        self.sel = len(thumbs)
        for i, it in enumerate(self.items):
            if (select == "gear" and it.kind == "gear") or (select == "clips" and it.action == self.enter_clips) or \
                    (isinstance(select, Path) and it.cap is not None and it.cap.path == select) or                     (isinstance(select, str) and select.startswith("label:") and it.kind != "thumb"
                     and it.label == select[6:]):
                self.sel = i
        if redraw:
            self.redraw()

    def gallery_changed(self):
        """A thumbnail finished loading (or a capture was added): refresh the row."""
        if self.closing or self.mode != "main":
            return
        cur = self.items[self.sel] if self.items else None
        if cur is not None and cur.cap is not None:     # on Latest: stay there, also for a newer capture
            newest = self.app.gallery.recent(1)
            select = newest[0].path if newest else cur.cap.path
        else:
            select = f"label:{cur.label}" if cur is not None else None
        self.enter_main(select=select)

    def enter_clips(self):
        if not self.app.capturing:
            return self.app.nothing_to_save()
        self.mode, self.title = "clips", "Save recent gameplay"
        avail = self.app.recorder.buffered_seconds(self.press.t)
        items = []
        lengths = list(self.app.cfg["clip_lengths_seconds"])
        if self.app.cfg["buffer_minutes"] >= 30 and 1800 not in lengths:
            lengths.append(1800)       # only when Echo keeps that much
        for sec in lengths:
            short = sec > avail + self.app.recorder.SEG
            items.append(Item(short_length(sec), f"Last {say_length(sec)}",
                              lambda sec=sec: self.do_clip(sec), glyph=False, dim=short,
                              sub=f"Only {clock(avail)} so far: saves all of it" if short else ""))
        items.append(Item(ICON_BACK, "Back", lambda: self.enter_main(select="clips")))
        self.items, self.sel = items, min(2, len(items) - 1)
        self.redraw()

    # viewer ---------------------------------------------------------------------
    def enter_viewer(self, cap, fade=True):
        s = self.s
        self.cap = cap
        self.mode = "viewer"
        self.title = capture_name(cap)[0]
        if cap.kind == "video":
            self.items = [Item(ICON_TRIM, "Trim", self.enter_trim, sub="Save a shorter copy"),
                          Item(ICON_DELETE, "Delete", self.enter_confirm),
                          Item(ICON_FOLDER, "Show in folder", self.do_reveal),
                          Item(ICON_BACK, "Back", self.leave_viewer)]
        else:
            self.items = [Item(ICON_DELETE, "Delete", self.enter_confirm),
                          Item(ICON_FOLDER, "Show in folder", self.do_reveal),
                          Item(ICON_BACK, "Back", self.leave_viewer)]
        self.sel = 0
        if self.card is None:
            avail_h = self.y0 + int(20 * s) - int(70 * s)
            vw = min(int(self.W * 0.5), 1440)
            vh = vw * 9 // 16
            if vh > avail_h - int(80 * s):
                vh = avail_h - int(80 * s)
                vw = vh * 16 // 9
            self.card = PreviewCard(self.app, vw - vw % 2, vh - vh % 2, self.W / 2, self.y0 + int(20 * s))
            set_owner(self.card.win.hwnd, self.win.hwnd)
            ct = self.card.win.top
            ct.bind("<Motion>", self._card_motion)
            ct.bind("<Button-1>", self._card_click)
            ct.bind("<B1-Motion>", self._card_motion)
            ct.bind("<ButtonRelease-1>", lambda e: setattr(self, "vol_drag", False))
            ct.bind("<MouseWheel>", self._card_wheel)
            ct.bind("<Leave>", self._card_leave)
            self.card.fade(255, 180)
        self.still = False
        self._clear_card_overlay()   # a photo never gets the video controls; trim's pause is gone
        self.app.gallery.ensure(cap)  # its length (for the seek bar), if it isn't known yet
        if cap.kind == "video":
            self.start_player()
        else:
            def load():
                try:
                    with Image.open(cap.path) as im:
                        im.draft("RGB", (self.card.vw, self.card.vh))
                        img = im.convert("RGB")
                        img.thumbnail((self.card.vw, self.card.vh), Image.LANCZOS)
                    self.app.post(lambda: self.card and self.card.put_image(img))
                except Exception:
                    log.exception("could not open screenshot")
            threading.Thread(target=load, daemon=True).start()
        self.redraw()

    def _nav_list(self):
        """Every capture, newest first, read once per preview session (not on every redraw)."""
        if getattr(self, "_nav_caps", None) is None:
            self._nav_caps = self.app.gallery.recent(200, load=False)   # each read when opened
            self._nav_index = {c.path: i for i, c in enumerate(self._nav_caps)}
        return self._nav_caps

    def _nav_pos(self):
        caps = self._nav_list()
        return (self._nav_index.get(self.cap.path, -1) if self.cap else -1), len(caps)

    def flip(self, step):
        """Up/Down or the arrows in the preview: the next newer (-1) or older (+1) capture."""
        caps = self._nav_list()
        i, _ = self._nav_pos()
        j = i + step
        if 0 <= j < len(caps):
            keep = self.sel
            self.stop_player()
            self._fid = -1
            self.enter_viewer(caps[j])
            self.sel = min(keep, len(self.items) - 1)
            self.redraw()

    def _position(self):
        i, n = self._nav_pos()
        return f"{i + 1} of {n}" if i >= 0 else ""

    # -- the < > arrows beside the preview -------------------------------------------
    def _nav_destroy(self):
        for a in getattr(self, "_arrows", {}).values():
            a.destroy()
        self._arrows, self._arrow_keys = {}, {}

    def _nav_sync(self):
        """Show the arrows only in the preview, and only where there is something to go to."""
        if not hasattr(self, "_arrows"):
            self._arrows, self._arrow_keys = {}, {}
        if self.card is None or not self.card.alive or self.mode not in ("viewer", "trim", "confirm"):
            return self._nav_destroy()
        i, n = self._nav_pos() if self.mode == "viewer" else (-1, 0)
        s, c = self.s, self.card
        cy = c.y + c.vy + c.vh // 2
        spots = {-1: (c.x + c.vx - int(10 * s) - int(54 * s), i > 0),          # newer, on the left
                 1: (c.x + c.vx + c.vw + int(10 * s) + int(54 * s), 0 <= i < n - 1)}  # older, right
        for step, (cx, ok) in spots.items():
            win = self._arrows.get(step)
            if win is None:
                win = self._arrows[step] = LayeredWindow(self.app.root, activate=False, shareable=True)
                set_owner(win.hwnd, self.win.hwnd)
                win.top.bind("<Button-1>", lambda e, st=step: self._arrow_click(st))
                win.top.bind("<Enter>", lambda e, st=step: self._arrow_hover(st))
                win.top.bind("<Leave>", lambda e: self._arrow_hover(None))
            hover = getattr(self, "_arrow_hover_step", None) == step
            key = (ok, hover, cx, cy)
            if self._arrow_keys.get(step) == key:
                continue
            self._arrow_keys[step] = key
            img, m = self._render_arrow(step, hover)
            win.draw(img, cx - img.width // 2, cy - img.height // 2, 255 if ok else 0)
            win.sync()

    def _render_arrow(self, step, hover):
        s = self.s
        d = int(58 * s)
        m = int(20 * s)
        img = Image.new("RGBA", (d + 2 * m, d + 2 * m), (0, 0, 0, 0))
        if hover:
            g = glow_sprite(d)
            paste_clipped(img, g, (img.width - g.width) // 2, (img.height - g.height) // 2)
            img.alpha_composite(rrect(d, d, d / 2, acc()), (m, m))
            col = on_acc()
        else:
            img.alpha_composite(rrect(d, d, d / 2, bgc("card", 225), fg(60), max(1, round(1.5 * s))), (m, m))
            col = fg()
        draw_centered(BlendDraw(img), img.width / 2, img.height / 2,
                      "\uE76B" if step < 0 else "\uE76C", ui_font("icons", 20 * s), col)
        return img, m

    def _arrow_hover(self, step):
        self._arrow_hover_step = step
        self._nav_sync()

    def _arrow_click(self, step):
        self.top.after(15, self._refocus)
        if self.mode == "viewer":
            self.flip(step)

    def start_player(self, a=0.0, b=None, start=None, hold=False):
        if self.player is None:
            self.player = media.VideoPlayer(self.app.ffmpeg, self.cap.path, (self.card.vw, self.card.vh))
            self.player.volume = float(self.app.cfg.get("preview_volume", 0.8))
            self.ctl_until = time.monotonic() + 2.5  # show the controls briefly when a clip opens
        self.player.play(a, b, start, hold=hold)
        if self._tick_id is None:
            self._tick()

    def _tick(self):
        self._tick_id = None
        if self.closing or self.card is None:
            return
        p = self.player
        if p and not self.still and p.frame is not None and p.frame_id != self._fid:
            self._fid = p.frame_id
            self.card.put(p.frame)
            if self.mode == "trim" and p.frame_id % 4 == 0:
                self.redraw()  # moves the playhead on the timeline
        if p and self.mode == "viewer":
            self._update_controls()
        elif getattr(self, "_ctl_key", None) is not None:
            self._ctl_key = None
            self.card.set_overlay(None)
        # 60 fps frames need frequent checks while a video plays; otherwise relax
        playing = p is not None and not p.paused and not self.still
        pointing = self._seek_hover() is not None      # the time follows the mouse, paused too
        self._tick_id = self.top.after(4 if playing else 15 if pointing else 40, self._tick)

    # -- the controls bar over the video (play/pause, time, seek, volume) ---------------
    def _update_controls(self):
        p, now = self.player, time.monotonic()
        show = p.paused or now < getattr(self, "ctl_until", 0) or getattr(self, "vol_drag", False)
        if show:
            # redraw ~4 times a second, and as the mouse moves along the seek bar
            key = (p.paused, int(p.pos * 4), round(p.volume, 3), self._seek_hover())
            if key != getattr(self, "_ctl_key", None):
                self._ctl_key = key
                self.card.set_overlay(self._render_controls())
                if p.paused:
                    self.card.refresh()
        elif getattr(self, "_ctl_key", None) is not None:
            self._ctl_key = None
            self.card.set_overlay(None)
            if p.paused:
                self.card.refresh()

    def _render_controls(self):
        s, card, p = self.s, self.card, self.player
        vw, vh = card.vw, card.vh
        bh = int(70 * s)
        col = Image.new("L", (1, bh))
        for y in range(bh):
            col.putpixel((0, y), int(215 * (y / (bh - 1)) ** 1.2))
        img = Image.new("RGBA", (vw, bh), (0, 0, 0, 255))
        img.putalpha(col.resize((vw, bh)))
        d = BlendDraw(img)
        cy = bh - int(28 * s)
        dur = max(0.1, self.cap.dur or 0.1)
        # play / pause
        bx = int(34 * s)
        draw_centered(d, bx, cy, ICON_PLAY if p.paused else "\uE769", ui_font("icons", 19 * s), WHITE)
        hits = {"play": (0, cy - int(26 * s), bx + int(22 * s), bh)}
        # time
        tf = ui_font("semibold", 14.5 * s)
        text = f"{clock(p.pos)} / {clock(dur)}"
        tx = bx + int(30 * s)
        d.text((tx, cy), text, font=tf, fill=WHITE, anchor="lm")
        # volume (right)
        vol_w = int(118 * s)
        vx1 = vw - int(28 * s)
        vx0 = vx1 - vol_w
        ix = vx0 - int(24 * s)
        draw_centered(d, ix, cy, "\uE74F" if p.volume <= 0.001 else "\uE767", ui_font("icons", 17 * s), WHITE)
        th, knob = max(3, int(4 * s)), int(13 * s)
        img.alpha_composite(rrect(vol_w, th, th / 2, (255, 255, 255, 70)), (vx0, cy - th // 2))
        fill = int(vol_w * p.volume)
        if fill >= th:
            img.alpha_composite(rrect(fill, th, th / 2, WHITE), (vx0, cy - th // 2))
        paste_clipped(img, rrect(knob, knob, knob / 2, WHITE), vx0 + fill - knob // 2, cy - knob // 2)
        hits["vol"] = (vx0 - int(8 * s), cy - int(20 * s), vx1 + int(8 * s), cy + int(20 * s))
        # progress (middle) - click to jump
        sx0, sx1 = int(tx + tf.getlength(text) + int(24 * s)), ix - int(30 * s)
        if sx1 - sx0 > int(60 * s):
            img.alpha_composite(rrect(sx1 - sx0, th, th / 2, (255, 255, 255, 60)), (sx0, cy - th // 2))
            done = int((sx1 - sx0) * min(1.0, p.pos / dur))
            if done >= th:
                img.alpha_composite(rrect(done, th, th / 2, WHITE), (sx0, cy - th // 2))
            hits["seek"] = (sx0, cy - int(18 * s), sx1, cy + int(18 * s))
            hover = self._seek_hover()
            if hover is not None:            # the time a click would jump to, above the mouse
                hx = max(sx0, min(sx1, hover - card.vx))
                tip, hf = clock((hx - sx0) / (sx1 - sx0) * dur), ui_font("semibold", 13.5 * s)
                mark = int(14 * s)
                img.alpha_composite(rrect(max(2, int(2 * s)), mark, 1, WHITE), (hx - int(s), cy - mark // 2))
                pw, ph = int(hf.getlength(tip) + 18 * s), int(23 * s)
                px = max(int(4 * s), min(vw - pw - int(4 * s), hx - pw // 2))
                py = cy - int(13 * s) - ph
                img.alpha_composite(rrect(pw, ph, ph / 2, (245, 245, 248, 255)), (px, py))
                draw_centered(d, px + pw / 2, py + ph / 2, tip, hf, (16, 16, 20, 255))
        # hit areas in the preview window's own coordinates
        oy = vh - bh
        self._ctl_hits = {k: (card.vx + x0, card.vy + oy + y0, card.vx + x1, card.vy + oy + y1)
                          for k, (x0, y0, x1, y1) in hits.items()}
        self._ctl_seek_x = (card.vx + sx0, card.vx + sx1)
        self._ctl_vol_x = (card.vx + vx0, card.vx + vx1)
        return (premul_bgra(img), 0, oy)

    def _seek_hover(self):
        """Where the mouse is along the seek bar (x in the preview window), or None."""
        m, r = getattr(self, "_card_mouse", None), getattr(self, "_ctl_hits", {}).get("seek")
        if m is None or r is None or not (self.cap and self.cap.dur) or getattr(self, "vol_drag", False) \
                or self.mode != "viewer":
            return None
        return m[0] if r[0] <= m[0] <= r[2] and r[1] <= m[1] <= r[3] else None

    def _seek_time(self, x):
        """(the time in the clip at x on the seek bar, how much time two pixels are)"""
        x0, x1 = self._ctl_seek_x
        dur = self.cap.dur or 0
        return max(0.0, min(1.0, (x - x0) / max(1, x1 - x0))) * dur, max(0.25, 2 * dur / max(1, x1 - x0))

    def _card_leave(self, e=None):
        self._card_mouse = None
        self._plan_seek()

    def _plan_seek(self):
        """The mouse rests on the seek bar: get that spot ready, so a click plays on at once."""
        if getattr(self, "_seek_plan", None):
            self.top.after_cancel(self._seek_plan)
            self._seek_plan = None
        if self._seek_hover() is None:
            if self.player:
                self.player.prepare(None)
            return

        def go():
            self._seek_plan = None
            x = self._seek_hover()
            if x is not None and self.player and not self.closing:
                self.player.prepare(*self._seek_time(x))
        self._seek_plan = self.top.after(40, go)

    def _ctl_hit(self, e, name):
        r = getattr(self, "_ctl_hits", {}).get(name) if getattr(self, "_ctl_key", None) is not None else None
        return r is not None and r[0] <= e.x <= r[2] and r[1] <= e.y <= r[3]

    def set_volume(self, v):
        v = min(1.0, max(0.0, v))
        if self.player:
            self.player.volume = v
        self.app.cfg["preview_volume"] = round(v, 2)
        self._vol_dirty = True

    def toggle_pause(self):
        if self.player and self.mode == "viewer":
            self.player.paused = not self.player.paused
            self.ctl_until = time.monotonic() + 2.5

    def _card_motion(self, e):
        if self.mode != "viewer" or not self.player:
            return
        self.ctl_until = time.monotonic() + 2.5
        self._card_mouse = (e.x, e.y)
        self._plan_seek()
        if getattr(self, "vol_drag", False):
            x0, x1 = self._ctl_vol_x
            self.set_volume((e.x - x0) / max(1, x1 - x0))

    def _card_click(self, e):
        self.top.after(15, self._refocus)
        if self.mode == "trim":
            return self.toggle_trim_pause()   # click the video while trimming: pause / play
        if self.mode != "viewer" or not self.player:
            return
        self.ctl_until = time.monotonic() + 2.5
        if self._ctl_hit(e, "vol"):
            self.vol_drag = True
            self._card_motion(e)
        elif self._ctl_hit(e, "seek"):
            t, near = self._seek_time(e.x)
            self.player.play(0.0, None, start=t, near=near)
        else:
            self.toggle_pause()  # click the video: pause / play

    def _card_wheel(self, e):
        if self.mode == "viewer" and self.player:
            self.set_volume(self.player.volume + e.delta / 120 * 0.05)
            self.ctl_until = time.monotonic() + 2.5

    def _save_volume(self):
        if getattr(self, "_vol_dirty", False):
            self._vol_dirty = False
            save_config(self.app.cfg)

    def stop_player(self):
        if self.player:
            self.player.stop()
            self.player = None
        if self._tick_id:
            self.top.after_cancel(self._tick_id)
            self._tick_id = None
        self._clear_card_overlay()   # no play bar left behind (e.g. over the next photo)

    def _clear_card_overlay(self):
        self._ctl_key = None
        self.trim_paused = False
        if self.card is not None:
            self.card.set_overlay(None)

    def leave_viewer(self):
        path = self.cap.path if self.cap else None
        self._save_volume()
        self.stop_player()
        card, self.card = self.card, None
        if card:
            card.fade(0, 140, done=card.destroy)
        self.enter_main(select=path)

    def do_reveal(self):
        subprocess.Popen(["explorer", "/select,", str(self.cap.path)])

    # delete ---------------------------------------------------------------------
    def enter_confirm(self):
        self.mode, self.title = "confirm", "Delete this capture?"
        self.items = [Item(ICON_DELETE, "Move to Recycle Bin", self.do_delete, color=RED,
                           sub="You can restore it from the Recycle Bin"),
                      Item(ICON_CLOSE, "Cancel", lambda: self.enter_viewer(self.cap))]
        self.sel = 1
        self.app.gallery.recent(2)     # the next one's picture is ready if you do delete this
        self.redraw()

    def do_delete(self):
        cap = self.cap
        self.stop_player()
        self.app.gallery.hide(cap.path)     # the next capture takes its place straight away

        def work():
            for attempt in range(10):  # the preview may hold the file for a moment
                try:
                    media.recycle(cap.path)
                    break
                except media.RecycleCancelled:
                    self.app.gallery.unhide(cap.path)
                    return                 # no Recycle Bin on that drive and you said No: it stays
                except Exception as e:
                    err = e
                    time.sleep(0.25)
            else:
                self.app.gallery.unhide(cap.path)
                self.app.post(lambda: self.app.toasts.show("Couldn't delete", str(err)[:140],
                                                           icon=ICON_ERROR, icon_color=RED, ms=6000))
                return
            self.app.gallery.refresh(cap)

        threading.Thread(target=work, daemon=True).start()
        self.cap = None
        card, self.card = self.card, None
        if card:
            card.fade(0, 140, done=card.destroy)
        self.enter_main()

    # trim ---------------------------------------------------------------
    def _timeline_geom(self):
        s = self.s
        tl_w = min(int(self.W * 0.62), int(1500 * s))
        return (self.W - tl_w) // 2, int(150 * s), tl_w, int(72 * s)

    def _load_strip(self):
        cap = self.cap
        if cap.path in self.strip:
            return
        self.strip[cap.path] = None
        x0, y0, tl_w, th = self._timeline_geom()

        def work():
            img = media.filmstrip(self.app.ffmpeg, cap.path, cap.dur, 14, th)
            if img is not None:
                img = img.resize((tl_w, th), Image.LANCZOS)
            self.strip = {cap.path: img}
            self.app.post(self.redraw)

        threading.Thread(target=work, daemon=True).start()

    def enter_trim(self):
        if not self.cap.dur:     # opened before its length was read: read it now (a moment)
            try:
                self.cap.dur = media.probe(self.app.ffmpeg, self.cap.path)[0]
            except Exception:
                log.exception("couldn't read the clip's length")
            if not self.cap.dur:
                self.app.toasts.show("Can't trim this clip", "Echo couldn't read how long it is.",
                                     icon=ICON_ERROR, icon_color=RED, ms=5000)
                return
        self.mode, self.title = "trim", "Trim"
        self.t_in, self.t_out, self.handle = 0.0, self.cap.dur, 0
        self._load_strip()
        self.still = False
        self._clear_card_overlay()
        self.start_player(self.t_in, self.t_out)
        self.redraw()

    def _restart_trim_playback(self):
        if self._debounce:
            self.top.after_cancel(self._debounce)

        def go():
            self._debounce = None
            if self.mode != "trim" or self.card is None:
                return
            if self.trim_paused:   # paused: show the exact frame at the handle being moved
                start = self.t_in if self.handle == 0 else max(self.t_in, self.t_out - 0.1)
                self.start_player(self.t_in, self.t_out, start, hold=True)
            else:
                start = self.t_in if self.handle == 0 else max(self.t_in, self.t_out - 2.0)
                self.start_player(self.t_in, self.t_out, start)

        self._debounce = self.top.after(150, go)

    def toggle_trim_pause(self):
        """Click the video (or Space) while trimming: pause with a big play button, or play on."""
        if self.mode != "trim" or self.card is None or self.player is None:
            return
        if not self.trim_paused:
            self.trim_paused = True
            self.player.paused = True
            self.card.set_overlay(self._render_big_play())
        else:
            self.trim_paused = False
            self.card.set_overlay(None)
            pos = self.player.pos
            if not (self.t_in <= pos < self.t_out - 0.2):
                pos = self.t_in
            self.start_player(self.t_in, self.t_out, pos)   # carries on from here, with sound
        self.card.refresh()
        self.redraw()

    def _render_big_play(self):
        s, card = self.s, self.card
        d = int(96 * s)
        m = int(24 * s)
        img = Image.new("RGBA", (d + 2 * m, d + 2 * m), (0, 0, 0, 0))
        img.alpha_composite(shadow_sprite(d, d, d / 2, m // 3, 140), (0, 0))
        img.alpha_composite(rrect(d, d, d / 2, (20, 21, 27, 200), (255, 255, 255, 90), max(1, round(1.5 * s))), (m, m))
        draw_centered(BlendDraw(img), img.width / 2 + int(3 * s), img.height / 2,
                      ICON_PLAY, ui_font("icons", 38 * s), WHITE)
        ox, oy = (card.vw - img.width) // 2, (card.vh - img.height) // 2
        return (premul_bgra(img), ox, oy)

    def draw_timeline(self, img, d):
        s = self.s
        x0, y0, tl_w, th = self._timeline_geom()
        self._title(d, x0, self.title)
        dur = max(0.1, self.cap.dur)
        X = lambda t: x0 + int(tl_w * min(max(t, 0), dur) / dur)
        strip = self.strip.get(self.cap.path)
        r = int(10 * s)
        if strip is not None:
            frame = strip.convert("RGBA")
            frame.putalpha(rrect(tl_w, th, r, WHITE).getchannel("A"))
            img.alpha_composite(frame, (x0, y0))
        else:
            img.alpha_composite(rrect(tl_w, th, r, bgc("strip")), (x0, y0))
        f = ui_font("regular", 17 * s)
        fb = ui_font("semibold", 17 * s)
        if self.mode == "trim":
            xi, xo = X(self.t_in), X(self.t_out)
            if xi > x0:
                img.alpha_composite(rrect(xi - x0, th, 0, (0, 0, 0, 170)), (x0, y0))
            if x0 + tl_w > xo:
                img.alpha_composite(rrect(x0 + tl_w - xo, th, 0, (0, 0, 0, 170)), (xo, y0))
            lw = max(2, round(3 * s))
            d.rectangle((xi, y0 - lw, xo, y0), fill=acc())
            d.rectangle((xi, y0 + th, xo, y0 + th + lw), fill=acc())
            if self.player and not self.still:
                px = X(self.player.pos)
                d.rectangle((px - 1, y0, px + 1, y0 + th), fill=(255, 255, 255, 200))
            for h, x in ((0, xi), (1, xo)):
                on = h == self.handle
                hw, hh = int(14 * s), th + int(22 * s)
                if on:
                    g = glow_sprite(hw * 3)
                    img.alpha_composite(g, (x - g.width // 2, y0 + th // 2 - g.height // 2))
                img.alpha_composite(rrect(hw, hh, hw / 2, acc() if on else fg(200)),
                                    (x - hw // 2, y0 - int(11 * s)))
                d.rectangle((x - 1, y0 + th // 2 - int(9 * s), x + 1, y0 + th // 2 + int(9 * s)),
                            fill=on_acc() if on else bgc("card"))
            parts = [("Start", tstamp(self.t_in), self.handle == 0), ("End", tstamp(self.t_out), self.handle == 1),
                     ("Length", tstamp(self.t_out - self.t_in), False)]
        text_y = y0 + th + int(54 * s)
        total = sum(fb.getlength(f"{a}  ") + f.getlength(b) for a, b, _ in parts) + int(48 * s) * (len(parts) - 1)
        x = self.W / 2 - total / 2
        for a, b, on in parts:
            d.text((x, text_y), a + "  ", font=fb, fill=fg(255 if on else 150), anchor="ls")
            x += fb.getlength(a + "  ")
            d.text((x, text_y), b, font=f, fill=fg(255 if on else 150), anchor="ls")
            x += f.getlength(b) + int(48 * s)
        self.hits = [(x0 - int(20 * s), y0 - int(30 * s), x0 + tl_w + int(20 * s), y0 + th + int(30 * s))]

    def _timeline_time(self, x):
        x0, _, tl_w, _ = self._timeline_geom()
        return max(0.0, min(self.cap.dur, (x - x0) / tl_w * self.cap.dur))

    def nudge(self, step):
        if self.mode == "trim":
            if self.handle == 0:
                self.t_in = max(0.0, min(self.t_in + step, self.t_out - 0.5))
            else:
                self.t_out = min(self.cap.dur, max(self.t_out + step, self.t_in + 0.5))
            self._restart_trim_playback()
        self.redraw()

    def enter_trim_save(self):
        """Enter in Trim: keep the original and save a new clip, or replace the original."""
        if self.t_out - self.t_in < 0.5:
            return
        self.mode, self.title = "trimsave", "Save the trimmed clip"
        self.items = [Item(ICON_SAVE, "Save as new clip", lambda: self.save_trim(replace=False),
                           sub="Your original is kept"),
                      Item(ICON_REPLACE, "Replace original", lambda: self.save_trim(replace=True),
                           sub="The original goes to the Recycle Bin"),
                      Item(ICON_BACK, "Back", self.back_to_trim, sub="Keep trimming")]
        self.sel = 0
        self.redraw()

    def back_to_trim(self):
        """Back from the save choice to Trim, with the start and end where they were."""
        self.mode, self.title = "trim", "Trim"
        self.redraw()

    def save_trim(self, replace=False):
        cap, a, b = self.cap, self.t_in, self.t_out
        if b - a < 0.5:
            return
        base = re.sub(r" \(trimmed(?: \d+)?\)$", "", cap.path.stem)
        out = cap.path.with_name(f"{base} (trimmed).mp4")
        n = 2
        with _name_lock:   # a trim still being written counts as taken too
            while out.exists() or out in _names_taken:
                out = cap.path.with_name(f"{base} (trimmed {n}).mp4")
                n += 1
            _names_taken.add(out)
        app = self.app
        toast = app.toasts.show("Replacing the original…" if replace else "Saving trimmed clip…", clock(b - a),
                                icon=ICON_TRIM, busy=True, ms=0)

        def work():
            try:
                # always written as a new file first: the original is only touched once it's safe
                media.trim(app.ffmpeg, cap.path, a, b, out, app.recorder.encoder or "cpu", app.cfg["quality"])
            except Exception as e:
                app.post(toast.dismiss)
                app._error("Couldn't trim the clip", e)
                return
            final, title, sub, failed = out, "Trimmed clip saved", clock(b - a), False
            if replace:
                final, problem = self._replace_with(cap, out)
                if problem:
                    failed = True
                    title, sub = "Saved as a new clip instead", f"Couldn't replace the original: {problem}"[:120]
                else:
                    title, sub = "Original replaced", f"{clock(b - a)}  \u00B7  the old one is in the Recycle Bin"
            try:
                thumb = media.frame_at(app.ffmpeg, final, max(0.0, b - a - 0.5))
            except Exception:
                log.exception("thumbnail of the trimmed clip failed")
                thumb = None
            app.gallery.prime(final, thumb, b - a)
            app.post(lambda: toast.set(title, sub, icon=ICON_TRIM, on_click=app._reveal(final),
                                       **({"icon_color": RED, "ms": 7000} if failed else {})))

        threading.Thread(target=work, daemon=True).start()
        self.leave_viewer()      # also lets go of the original (the preview had it open)

    def _replace_with(self, cap, new):
        """Put the trimmed `new` file in place of the capture: the original goes to the Recycle Bin,
        and the new one takes its name and date. Returns (path now, problem or None)."""
        src = cap.path
        try:
            mtime = src.stat().st_mtime
        except OSError:
            mtime = None
        err = None
        for attempt in range(20):       # the preview may still hold the file for a moment
            try:
                media.recycle(src)
                err = None
                break
            except media.RecycleCancelled:
                return new, "you chose to keep it"      # asked once: never ask again
            except Exception as e:
                err = e
                time.sleep(0.25)
        if err is not None:
            log.warning("couldn't recycle %s for replace: %s", src, err)
            return new, "it's in use or can't be moved to the Recycle Bin"
        self.app.gallery.refresh(cap)
        target = src.with_suffix(".mp4")
        if target.exists():                  # (an .mkv original next to an .mp4 of the same name)
            return new, None
        try:
            media.safe_replace(new, target, tries=20)   # antivirus may be reading the new file
            if mtime:
                os.utime(target, (time.time(), mtime))   # keeps its place among your captures
            return target, None
        except OSError as e:
            log.warning("couldn't rename the trimmed clip: %s", e)
            return new, None

    # settings -------------------------------------------------------------------
    def enter_settings(self):
        self.mode, self.title = "settings", "Settings"
        self.scfg = dict(self.app.cfg, **self.app.pending_cfg)   # incl. changes waiting for a recording
        self.rows = setting_rows(self.scfg)
        self.srow, self.snote, self._tab_hover = 0, None, None
        self._news = None          # the What's new page over Settings, while it's open
        refresh_mic_names(lambda changed: changed and self.app.post(self._mics_listed))
        self._svalues = {}
        self._list_key = None
        self.scard = LayeredWindow(self.app.root, activate=False, shareable=True)
        set_owner(self.scard.hwnd, self.win.hwnd)
        self.scard.top.bind("<Button-1>", self._settings_click)
        self.scard.top.bind("<Motion>", self._settings_hover)
        self.scard.top.bind("<MouseWheel>", self._settings_wheel)
        self.scard.top.bind("<Leave>", self._settings_leave)
        self.draw_settings_card(first=True)
        self.redraw()

    def _mics_listed(self):
        if self.mode == "settings" and self.scard and not self.closing:
            self.rows = setting_rows(self.scfg)
            self._list_key = None
            self.draw_settings_card()

    def draw_settings_panel(self, img, d):
        pass  # the Settings panel above has its own title; the bar below only shows hints

    def value_of(self, row):
        if row.key in ("videos_folder", "autostart"):
            # these live on disk / in the registry: look them up once per visit to Settings,
            # not on every redraw (that kept waking an external save drive while scrolling)
            cache = self.__dict__.setdefault("_svalues", {})
            if row.key not in cache:
                cache[row.key] = (str(videos_folder(self.scfg)) if row.key == "videos_folder" else
                                  autostart_on())
            return cache[row.key]
        return self.scfg.get(row.key)

    def set_value(self, row, v):
        self.__dict__.get("_svalues", {}).pop(row.key, None)
        if row.key == "videos_folder":
            reg_set("VideosFolder", v)
            self.scfg["save_folder"] = ""
        elif row.key == "autostart":
            self.app.set_autostart(bool(v))
        else:
            self.scfg[row.key] = v
            if row.key == "menu_style":     # show the new style straight away, everywhere at once
                set_theme(v)
                self.bg = self._background()
                self._draw_settings_card_now()
                self._redraw_now()
                return
            if row.key == "quality":
                self.scfg["max_bitrate_mbps"] = next((mb for q, _, mb in QUALITY if q == v), self.scfg["max_bitrate_mbps"])
        self.draw_settings_card()

    def change(self, step):
        row = self.rows[self.srow]
        if row.kind == "toggle":
            self.set_value(row, not self.value_of(row))
        elif row.kind == "choice":
            opts = [v for v, _ in row.options]
            cur = self.value_of(row)
            i = opts.index(cur) if cur in opts else -1
            j = max(0, min(len(opts) - 1, i + step)) if i >= 0 else 0
            if j != i:
                self.set_value(row, opts[j])

    def activate_setting(self):
        row = self.rows[self.srow]
        if row.kind == "toggle":
            self.change(1)
        elif row.kind == "choice":
            opts = [v for v, _ in row.options]
            cur = self.value_of(row)
            i = opts.index(cur) if cur in opts else -1
            self.set_value(row, opts[(i + 1) % len(opts)])
        elif row.kind == "folder":
            self.pick_folder(row)
        elif row.kind == "hotkey":
            self.capture_hotkey(row)
        elif row.kind == "link":
            self.open_link(row.options)
        elif row.kind == "button":
            getattr(self.app, row.options[1])()

    def open_link(self, url):
        """Open a web page; the menu closes so the browser comes to the front (no taskbar flash)."""
        self.close(restore_focus=False)
        try:
            os.startfile(url)
        except OSError:
            log.exception("couldn't open %s", url)

    def pick_folder(self, row):
        if self.modal:
            return
        self.modal = True
        self.scard.move(self.scard.x, self.scard.y, 0)
        owner, start = self.win.hwnd, str(self.value_of(row))

        def work():   # its own thread: the picker needs its own COM setup, and Echo stays responsive
            try:
                path = choose_folder(owner, row.label, start)
            except Exception:
                log.exception("folder picker failed")
                path = None
            self.app.post(lambda: self._folder_picked(row, path))
        threading.Thread(target=work, daemon=True, name="folder-picker").start()

    def _folder_picked(self, row, path):
        self.modal = False
        if self.closing or self.mode != "settings" or not self.scard:
            return
        self.scard.move(self.scard.x, self.scard.y, 255)
        force_foreground(self.win.hwnd)
        self.top.focus_force()
        if path:
            try:
                Path(path).mkdir(parents=True, exist_ok=True)
                self.set_value(row, str(Path(path)))
            except OSError as e:
                self._note(f"Can't use that folder: {e}"[:160])
        self.draw_settings_card()

    def capture_hotkey(self, row):
        self.capturing_key = row.key
        self.app.hotkeys_paused = True
        self.draw_settings_card()

        def work():
            import keyboard
            try:
                hk = keyboard.read_hotkey(suppress=False)
            except Exception:
                hk = None
            self.app.post(lambda: self._hotkey_captured(row, hk))

        threading.Thread(target=work, daemon=True).start()

    def _note(self, text, color=AMBER, secs=4.0):
        """A short message in the Settings footer (instead of a pop-up)."""
        self.snote = (text, color, time.monotonic() + secs)
        self.draw_settings_card()
        self.top.after(int(secs * 1000) + 50, self.draw_settings_card)

    def _hotkey_captured(self, row, hk):
        # (the app's own timer: the menu may have closed meanwhile, and then all shortcuts stayed off)
        self.app.root.after(300, lambda: setattr(self.app, "hotkeys_paused", False))
        self.capturing_key = None
        if self.closing:
            return
        mods = {"ctrl", "alt", "shift", "windows", "left windows", "right windows", "alt gr"}
        if hk in (None, "esc"):
            pass
        elif hk in ("delete", "backspace"):
            if row.optional:
                self.set_value(row, "")
            else:
                return self._note("This shortcut can't be turned off. Pick new keys instead.")
        else:
            parts = hk.split("+")
            fkey = re.fullmatch(r"f\d{1,2}", parts[-1])
            if not any(p in mods for p in parts) and not fkey:
                return self._note(f"Add Ctrl, Alt or Shift: “{hk}” alone would trigger while you type.")
            if set(parts) & mods == {"shift"} and len(parts[-1]) == 1:
                # Shift+A is just a capital A: it would fire every time you type one
                return self._note(f"Shift alone isn't enough: “{hk}” is what you type for a capital. Add Ctrl or Alt.")
            if any(same_hotkey(self.scfg.get(k), hk) for k in HOTKEY_KEYS if k != row.key):
                return self._note("Another Echo shortcut already uses those keys.")
            stand_in = getattr(self.app, "_menu_hk_active", None)   # the menu's keys for now
            if row.key != "menu_hotkey" and same_hotkey(stand_in, hk):
                return self._note("The menu is using those keys for now. Pick other keys.")
            self.set_value(row, hk)
        self.draw_settings_card()

    # -- look ------------------------------------------------------------------
    ROW_H = 60
    TAB_ICONS = {"Shortcuts": "\uE765", "Saving": "\uE8B7", "Video": "\uE714", "Sound": "\uE767",
                 "Look": "\uE790", "System": "\uE713"}

    def _tabs(self):
        """[(name, [row indexes]), ...]: one tab per group of settings, in order."""
        out = []
        for i, r in enumerate(self.rows):
            if not out or out[-1][0] != r.group:
                out.append((r.group, []))
            out[-1][1].append(i)
        return out

    def _tab_of(self, i):
        return next(t for t, (_, idx) in enumerate(self._tabs()) if i in idx)

    def go_tab(self, t):
        """Show tab `t` (wraps around), with its first setting selected."""
        tabs = self._tabs()
        self.srow = tabs[t % len(tabs)][1][0]
        self.draw_settings_card()

    def _panel_masks(self, W, H, r, bw):
        """The panel's rounded shape and its border as masks: made once per size, then only
        coloured in, so changing the menu style redraws Settings instantly."""
        key = (W, H, r, bw)
        if getattr(self, "_masks_key", None) != key:
            ss = 3
            masks = []
            for kw in ({"fill": 255}, {"outline": 255, "width": int(bw * ss)}):
                big = Image.new("L", (W * ss, H * ss), 0)
                ImageDraw.Draw(big).rounded_rectangle((0, 0, W * ss - 1, H * ss - 1), radius=int(r * ss), **kw)
                masks.append(big.resize((W, H), Image.LANCZOS))
            self._masks, self._masks_key = masks, key
        return self._masks

    def draw_settings_card(self, first=False):
        """Ask for the Settings panel to be redrawn. Many requests in a burst (a held arrow key)
        become one redraw once Echo has caught up."""
        if first:
            return self._draw_settings_card_now(first=True)
        if not getattr(self, "_card_pending", None):
            self._card_pending = self.top.after_idle(self._draw_settings_card_now)

    def _draw_settings_card_now(self, first=False):
        self._card_pending = None
        if not self.scard or not self.scard.alive:
            return
        s = self.s
        tabs = self._tabs()
        cur = self._tab_of(self.srow)
        W, side = int(1026 * s), int(250 * s)            # the panel, and its tab column on the left
        left, pad = side + int(60 * s), int(58 * s)      # where the settings start / end
        row_h = int(self.ROW_H * s)
        head = int(112 * s)
        list_h = max(len(ix) for _, ix in tabs) * row_h  # the same size on every tab
        help_y = head + list_h + int(18 * s)
        help_h = int(104 * s)
        H = help_y + help_h + int(34 * s)
        bw = max(1, round(1.5 * s))
        r = 26 * s

        # a solid rounded panel (no outline); the tab column is a shade lighter
        shape, _ = self._panel_masks(W, H, r, bw)
        img = tinted(T["shade"], 255, shape)   # fully solid: at 250 bright pages showed through
        img.alpha_composite(tinted(T["fg"], 9, shape.crop((0, 0, side, H))))
        img.alpha_composite(Image.new("RGBA", (bw, H - 2 * int(r)), fg(34)), (side, int(r)))
        d = BlendDraw(img)

        # left: title, the tabs, the version
        tx = int(26 * s)
        d.text((tx + int(10 * s), int(70 * s)), "Settings", font=ui_font("semibold", 30 * s), fill=fg(), anchor="ls")
        tf, icf = ui_font("semibold", 17 * s), ui_font("icons", 17 * s)
        tab_h, gap = int(50 * s), int(6 * s)
        ty = int(100 * s)
        self._tab_boxes = []
        for t, (name, _) in enumerate(tabs):
            on = t == cur
            hov = getattr(self, "_tab_hover", None) == t and not on
            w = side - 2 * tx
            if on:
                img.alpha_composite(rrect(w, tab_h, tab_h / 2, acc()), (tx, ty))
            elif hov:
                img.alpha_composite(rrect(w, tab_h, tab_h / 2, fg(20)), (tx, ty))
            cy = ty + tab_h // 2
            draw_centered(d, tx + int(30 * s), cy, self.TAB_ICONS.get(name, ""), icf,
                          on_acc() if on else fg(220 if hov else 150))
            d.text((tx + int(56 * s), cy), name, font=tf, fill=on_acc() if on else fg(235 if hov else 185),
                   anchor="lm")
            self._tab_boxes.append((t, tx, ty, tx + w, ty + tab_h))
            ty += tab_h + gap
        d.text((tx + int(10 * s), H - int(30 * s)), f"Echo {APP_VERSION}", font=ui_font("regular", 14 * s),
               fill=fg(95), anchor="ls")

        # right: the tab's name, its settings, and what the selected one does
        d.text((left - int(6 * s), int(70 * s)), tabs[cur][0], font=ui_font("semibold", 24 * s),
               fill=fg(235), anchor="ls")
        self._row_boxes, self._value_boxes = [], []
        for k, i in enumerate(tabs[cur][1]):
            self._draw_setting_row(img, d, i, head + k * row_h, W, pad, 0, on=i == self.srow, left=left)
        row = self.rows[self.srow]
        bx = left - int(28 * s)
        bwid = W - pad + int(28 * s) - bx
        img.alpha_composite(rrect(bwid, help_h, 18 * s, fg(14), fg(30), max(1, round(s))), (bx, help_y))
        self._draw_settings_help(img, d, row, bx, help_y, bwid, help_h)
        if getattr(self, "_news", None) is not None:
            self._draw_news(img, shape, W, H)

        # in the middle of the screen, always clear of the key hints at the bottom
        x = (self.W - W) // 2
        y = max(int(12 * s), min((self.sh - H) // 2, self.sh - int(84 * s) - H))
        if first:
            self.scard.draw(img, x, y + int(24 * s), 0)
            self.scard.animate((x, y, 255), 220)
        else:
            self.scard.draw(img, x, y)

    # -- What's new: a page in the middle of Settings ------------------------------
    def show_news(self, changes):
        """Open What's new over Settings: `changes` is the list, None while it loads, "error" if it
        couldn't be read."""
        if self.mode != "settings" or self.closing or self.capturing_key:
            return
        hover = (self._news or {}).get("hover")
        self._news = {"changes": changes, "hover": hover}
        self.draw_settings_card()

    def close_news(self):
        if getattr(self, "_news", None) is not None:
            self._news = None
            if self.scard:
                self.scard.top.config(cursor="")
            self.draw_settings_card()

    def _draw_news(self, img, shape, W, H):
        s, news = self.s, self._news
        img.alpha_composite(tinted(T["shade"], 185, shape))       # Settings fades back behind it
        changes = news["changes"]
        sw, pad = int(640 * s), int(30 * s)
        tf, sf = ui_font("semibold", 21 * s), ui_font("regular", 15 * s)
        bf, btf = ui_font("regular", 16 * s), ui_font("semibold", 15.5 * s)
        line_h, gap, dia, btn_h = int(24 * s), int(9 * s), int(48 * s), int(44 * s)
        top = pad + dia + int(22 * s) + int(22 * s)       # heading, line, space
        bottom = int(28 * s) + btn_h + pad                 # space, buttons
        room = H - int(56 * s) - top - bottom              # the page always fits inside Settings
        textw = sw - 2 * pad - int(22 * s)
        items, used = [], 0
        if isinstance(changes, list):
            maxl = max(1, room // line_h - 1)       # (one line kept for "…and more")
            for c in (changes or ["Fixes and improvements."]):
                lines = wrap_text(str(c), bf, textw, 4)
                if used + len(lines) + (len(items) * gap) // line_h > maxl:
                    items.append(["\u2026and more on the Echo page"])
                    break
                items.append(lines)
                used += len(lines)
        else:
            msg = ("Loading\u2026" if changes is None else
                   "Couldn't load what's new. Check your internet connection, or see every update on the Echo page.")
            items.append(wrap_text(msg, bf, textw, 3))
        body = sum(len(l) * line_h for l in items) + gap * (len(items) - 1)
        sh = min(H - int(56 * s), top + body + bottom)
        sx, sy = (W - sw) // 2, (H - sh) // 2
        blur = max(2, int(14 * s))
        paste_clipped(img, shadow_sprite(sw, sh, int(22 * s), blur, 170), sx - blur * 3, sy - blur * 3 + int(6 * s))
        img.alpha_composite(rrect(sw, sh, int(22 * s), bgc("panel", 255), fg(30), max(1, round(s))), (sx, sy))
        d = BlendDraw(img)
        x0, y = sx + pad, sy + pad
        cx, cy = x0 + dia // 2, y + dia // 2
        g = glow_sprite(dia)
        paste_clipped(img, g, cx - g.width // 2, cy - g.height // 2)
        img.alpha_composite(rrect(dia, dia, dia / 2, acc()), (cx - dia // 2, cy - dia // 2))
        draw_centered(d, cx, cy, ICON_NEWS, ui_font("icons", 20 * s), on_acc())
        tx = x0 + dia + int(16 * s)
        d.text((tx, cy - int(2 * s)), f"What's new in Echo {APP_VERSION}", font=tf, fill=fg(), anchor="ls")
        d.text((tx, cy + int(6 * s)), "The version you have", font=sf, fill=fg(150), anchor="lt")
        y += dia + int(22 * s)
        img.alpha_composite(Image.new("RGBA", (sw - 2 * pad, max(1, round(s))), fg(30)), (x0, y))
        y += int(22 * s)
        for lines in items:
            plain = not isinstance(changes, list) or lines[0].startswith("\u2026")
            if not plain:
                r = int(3 * s)
                bx, by = x0 + int(5 * s), y + line_h // 2
                d.ellipse((bx - r, by - r, bx + r, by + r), fill=fg(200))
            for k, ln in enumerate(lines):
                d.text((x0 + (0 if plain else int(22 * s)), y + k * line_h + line_h // 2), ln, font=bf,
                       fill=fg(150 if plain else 230), anchor="lm")
            y += len(lines) * line_h + gap
        # buttons: All updates (quiet) and Close (like the selected item)
        by = sy + sh - pad - btn_h
        bw_c, bw_a = int(120 * s), int(150 * s)
        cxb = sx + sw - pad - bw_c
        axb = cxb - int(10 * s) - bw_a
        hv = news.get("hover")
        self._news_boxes = {"close": (cxb, by, cxb + bw_c, by + btn_h)}
        if RELEASES_PAGE:
            self._news_boxes["all"] = (axb, by, axb + bw_a, by + btn_h)
            img.alpha_composite(rrect(bw_a, btn_h, btn_h / 2, fg(34 if hv == "all" else 16), fg(60),
                                      max(1, round(s))), (axb, by))
            draw_centered(d, axb + bw_a / 2, by + btn_h / 2, "All updates", btf, fg(255 if hv == "all" else 210))
        img.alpha_composite(rrect(bw_c, btn_h, btn_h / 2, acc() if hv == "close" else acc(232)), (cxb, by))
        draw_centered(d, cxb + bw_c / 2, by + btn_h / 2, "Close", btf, on_acc())
        self._news_rect = (sx, sy, sx + sw, sy + sh)

    def _news_hit(self, e):
        return next((k for k, (x0, y0, x1, y1) in getattr(self, "_news_boxes", {}).items()
                     if x0 <= e.x <= x1 and y0 <= e.y <= y1), None)

    def _news_click(self, e):
        what = self._news_hit(e)
        x0, y0, x1, y1 = getattr(self, "_news_rect", (0, 0, 0, 0))
        if what == "all":
            self.open_link(RELEASES_PAGE)
        elif what == "close" or not (x0 <= e.x <= x1 and y0 <= e.y <= y1):   # or a click beside it
            self.close_news()

    def _draw_settings_help(self, img, d, row, bx, by, bw, bh):
        s = self.s
        hf = ui_font("regular", 16.5 * s)
        line_h = int(25 * s)
        note = getattr(self, "snote", None)
        if note and note[2] > time.monotonic():
            lines, color, extra = wrap_text(note[0], hf, bw - int(56 * s), 3), note[1], None
        else:
            text = row.help
            if row.key == "buffer_minutes":
                gb = self.scfg["buffer_minutes"] * bitrate_cap(self.scfg) * 60 / 8 / 1000
                text += f" Uses up to about {gb:.1f} GB of temporary space."
            elif row.key == "quality":
                text = self._quality_help()
            elif row.key == "resolution":
                (w, h), (sw, sh) = recording_size(self.scfg)
                gb = bitrate_cap(self.scfg) * 600 / 8 / 1000
                text = (f"Records in {resolution_name(w, h)} ({w}×{h}), up to about {gb:.1f} GB per 10 minutes. "
                        + ("Smaller sizes make smaller files that are easier to share."
                           if (w, h) == (sw, sh) else
                           f"Your screen is {resolution_name(sw, sh)}: the picture is shrunk while recording."))
            meter = row.key in self.MIC_ROWS
            lines, color = wrap_text(text, hf, bw - int(56 * s) - (int(260 * s) if meter else 0), 3), fg(235)
            extra = "Changing this restarts background recording." if row.restart else None
        n = len(lines) + (1 if extra else 0)
        ty = by + (bh - n * line_h) // 2 + line_h // 2
        for line in lines:
            d.text((bx + int(28 * s), ty), line, font=hf, fill=color, anchor="lm")
            ty += line_h
        if extra:
            d.text((bx + int(28 * s), ty), extra, font=ui_font("regular", 14.5 * s), fill=fg(130), anchor="lm")
        self._draw_mic_meter(img, d, row, bx + bw - int(28 * s), by + bh // 2)

    def _quality_help(self):
        """e.g. "Records in 4K (3840×2160) at 60 fps. Highest: the most detail, biggest
        files, up to about 7.5 GB per 10 minutes." """
        q = self.scfg.get("quality")
        name = next((label for v, label, _ in QUALITY if v == q), "This setting")
        gb = bitrate_cap(self.scfg) * 600 / 8 / 1000
        (w, h), _ = recording_size(self.scfg)
        where = f"Records in {resolution_name(w, h)} ({w}×{h}) at {self.scfg.get('fps', 60)} fps. "
        return (f"{where}{name}: {QUALITY_SAYS.get(q, 'how much detail videos keep')}, "
                f"up to about {gb:.1f} GB per 10 minutes.")

    MIC_ROWS = ("record_mic", "mic_device", "mic_volume")

    def _mic_meter_for(self, row):
        """Run the level meter only while a microphone setting is selected."""
        want = self.scfg.get("mic_device", "") if row is not None and row.key in self.MIC_ROWS else None
        cur = getattr(self, "_meter", None)
        if cur is not None and (want is None or cur.name != want):
            cur.close()
            self._meter = cur = None
        if want is not None and cur is None:
            import echo_audio
            self._meter = echo_audio.MicMeter(want)
            self._meter_tick()

    def _meter_tick(self):
        m = getattr(self, "_meter", None)
        if m is None or self.closing or self.mode != "settings":
            return
        self.draw_settings_card()
        self.top.after(140, self._meter_tick)

    def _draw_mic_meter(self, img, d, row, right, cy):
        self._mic_meter_for(row)
        m = getattr(self, "_meter", None)
        if m is None:
            return
        s = self.s
        w, h = int(170 * s), int(8 * s)
        x = right - w
        lf = ui_font("semibold", 13 * s)
        if m.level < 0:
            d.text((right, cy), "Can't open this mic", font=lf, fill=AMBER, anchor="rm")
            return
        d.text((x - int(14 * s), cy), "INPUT", font=lf, fill=fg(120), anchor="rm")
        img.alpha_composite(rrect(w, h, h / 2, fg(30)), (x, cy - h // 2))
        fill = int(w * m.level)
        if fill >= h:
            color = GREEN if m.level < 0.85 else AMBER
            img.alpha_composite(rrect(fill, h, h / 2, color), (x, cy - h // 2))

    def _draw_setting_row(self, layer, d, i, y, W, pad, head, on=None, left=None):
        s = self.s
        row = self.rows[i]
        on = i == self.srow if on is None else on
        rh = int(self.ROW_H * s)
        left = pad if left is None else left
        x0, x1 = left - int(28 * s), W - pad + int(28 * s)
        cy = y + rh // 2
        if on:
            ph = rh - int(4 * s)
            gk = (ph, x1 - x0, T["glow"], T["glow_a"])
            if getattr(self, "_row_glow", (None,))[0] != gk:
                g = glow_sprite(ph)
                self._row_glow = (gk, g.resize((x1 - x0 + g.width - ph, g.height)))
            g = self._row_glow[1]
            paste_clipped(layer, g, x0 - (g.width - (x1 - x0)) // 2, cy - g.height // 2)
            paste_clipped(layer, rrect(x1 - x0, ph, ph / 2, acc()), x0, cy - ph // 2)
        dia = int(38 * s)
        icx = left + dia // 2 - int(6 * s)
        disc = rrect(dia, dia, dia / 2, on_acc() if on else fg(24),
                     None if on else fg(40), max(1, round(s)))
        paste_clipped(layer, disc, icx - dia // 2, cy - dia // 2)
        draw_centered(d, icx, cy, row.icon, ui_font("icons", 17 * s), acc() if on else fg(225))
        col = on_acc() if on else fg()
        dim = on_acc(150) if on else fg(140)
        d.text((icx + dia // 2 + int(20 * s), cy), row.label, font=ui_font("semibold", 18 * s), fill=col, anchor="lm")
        self._draw_value(layer, d, row, i, W - pad, cy, on, col, dim, head)
        self._row_boxes.append((i, x0, head + y, x1, head + y + rh))

    def _draw_value(self, img, d, row, i, right, cy, on, col, dim, head):
        s = self.s
        vf = ui_font("regular", 17 * s)
        v = self.value_of(row)
        if self.capturing_key == row.key:
            d.text((right, cy), "Press the new keys…   Esc cancels", font=vf, fill=col, anchor="rm")
            return
        if row.kind == "toggle":
            w, h = int(54 * s), int(30 * s)
            if on:
                track, knob = (on_acc() if v else on_acc(55)), (acc() if v else on_acc(170))
            else:
                track, knob = (acc(235) if v else fg(38)), (on_acc() if v else fg(190))
            paste_clipped(img, rrect(w, h, h / 2, track), right - w, cy - h // 2)
            k = h - int(8 * s)
            kx = right - w + (w - k - int(4 * s) if v else int(4 * s))
            paste_clipped(img, rrect(k, k, k / 2, knob), kx, cy - k // 2)
            self._value_boxes.append(("toggle", i, (right - w - int(10 * s), head + cy - h, right + int(10 * s), head + cy + h)))
        elif row.kind == "choice":
            labels = dict(row.options)
            keys = [o for o, _ in row.options]
            text = labels.get(v, f"Custom ({v})")
            idx = keys.index(v) if v in labels else -1
            can_dec, can_inc = idx > 0, 0 <= idx < len(keys) - 1
            cf = ui_font("icons", 12 * s)
            hit = int(22 * s)
            rx = right - int(10 * s)
            draw_centered(d, rx, cy, "", cf, col if can_inc else dim)
            tx = right - int(34 * s)
            d.text((tx, cy), text, font=vf, fill=col, anchor="rm")
            lx = tx - vf.getlength(text) - int(24 * s)
            draw_centered(d, lx, cy, "", cf, col if can_dec else dim)
            self._value_boxes.append(("dec", i, (lx - hit, head + cy - hit, lx + hit, head + cy + hit)))
            self._value_boxes.append(("inc", i, (rx - hit, head + cy - hit, rx + hit, head + cy + hit)))
        elif row.kind == "hotkey":
            if not v:
                d.text((right, cy), "Off", font=vf, fill=dim, anchor="rm")
                return
            kf = ui_font("semibold", 14 * s)
            kh = int(30 * s)
            x = right
            for part in reversed(v.split("+")):
                label = part.capitalize() if len(part) > 1 else part.upper()
                kw = int(kf.getlength(label)) + int(22 * s)
                x -= kw
                fill = on_acc(18) if on else fg(20)
                line = on_acc(110) if on else fg(90)
                paste_clipped(img, rrect(kw, kh, 8 * s, fill, line, max(1, round(1.2 * s))), x, cy - kh // 2)
                draw_centered(d, x + kw / 2, cy, label, kf, col)
                x -= int(8 * s)
        elif row.kind == "button":
            bf = ui_font("semibold", 15 * s)
            bh = int(34 * s)
            bw_ = int(bf.getlength(row.options[0])) + int(36 * s)
            paste_clipped(img, rrect(bw_, bh, bh / 2, on_acc(22) if on else fg(16), on_acc(120) if on else fg(70),
                                     max(1, round(1.2 * s))), right - bw_, cy - bh // 2)
            draw_centered(d, right - bw_ / 2, cy, row.options[0], bf, col)
        elif row.kind == "link":
            text = "Ko-fi  ↗" if "ko-fi" in str(row.options) else "Open  ↗"
            d.text((right, cy), text, font=vf, fill=col, anchor="rm")
        elif row.kind == "folder":
            maxw = int(380 * s)
            text = str(v)
            while vf.getlength(text) > maxw and len(text) > 8:
                text = "…" + text[4:]
            d.text((right, cy), text, font=vf, fill=col, anchor="rm")

    def _settings_hit(self, e):
        for i, x0, y0, x1, y1 in getattr(self, "_row_boxes", []):
            if x0 <= e.x <= x1 and y0 <= e.y <= y1:
                return i
        return None

    def _settings_wheel(self, e):
        if self.mode != "settings" or self.capturing_key or self._news is not None:
            return
        self.srow = max(0, min(len(self.rows) - 1, self.srow + (1 if e.delta < 0 else -1)))
        self.draw_settings_card()

    def _tab_hit(self, e):
        for t, x0, y0, x1, y1 in getattr(self, "_tab_boxes", []):
            if x0 <= e.x <= x1 and y0 <= e.y <= y1:
                return t
        return None

    def _settings_leave(self, e):
        if self._news is not None and self._news.get("hover"):
            self._news["hover"] = None
            self.draw_settings_card()
        if getattr(self, "_tab_hover", None) is not None:
            self._tab_hover = None
            self.draw_settings_card()

    def _settings_hover(self, e):
        if self._news is not None:
            h = self._news_hit(e)
            self.scard.top.config(cursor="hand2" if h else "")
            if h != self._news.get("hover"):
                self._news["hover"] = h
                self.draw_settings_card()
            return
        t = self._tab_hit(e)
        if t != getattr(self, "_tab_hover", None):
            self._tab_hover = t
            self.draw_settings_card()
        i = self._settings_hit(e)
        if i is not None and i != self.srow and not self.capturing_key:
            self.srow = i
            self.draw_settings_card()

    def _refocus(self):
        """Clicking Echo's own panels must never take keyboard focus away from the menu."""
        if not self.closing and not self.modal:
            force_foreground(self.win.hwnd)
            self.top.focus_force()
            # Settings and the preview are owned by the menu window (set_owner), so Windows keeps
            # them above the menu bar even while it takes focus: no flicker.

    def _settings_click(self, e):
        self.top.after(15, self._refocus)
        log.info("settings click at %s,%s", e.x, e.y)
        if self.capturing_key:
            return
        if self._news is not None:
            return self._news_click(e)
        t = self._tab_hit(e)
        if t is not None:
            return self.go_tab(t)
        for kind, i, (x0, y0, x1, y1) in getattr(self, "_value_boxes", []):
            if x0 <= e.x <= x1 and y0 <= e.y <= y1:
                self.srow = i
                self.change(-1 if kind == "dec" else 1)
                return
        i = self._settings_hit(e)
        if i is None:
            return
        self.srow = i
        if self.rows[i].kind in ("folder", "hotkey", "link", "button"):
            self.activate_setting()
        elif self.rows[i].kind == "toggle":
            self.change(1)
        else:
            self.draw_settings_card()  # clicking a choice's name only selects it

    def leave_settings(self):
        if getattr(self, "_meter", None):
            self._meter.close()
            self._meter = None
        app, new = self.app, self.scfg
        changed = {k for k in DEFAULTS if new.get(k) != app.cfg.get(k)}
        if self.scard:
            sc, self.scard = self.scard, None
            sc.animate((sc.x, sc.y + int(20 * self.s), 0), 140, done=sc.destroy)
        if changed:
            save_config(new)
            if changed & RESTART_KEYS:
                if app.recorder.rec_start:
                    # video settings can't change mid-recording: they start once it's saved
                    app.cfg.update({k: new[k] for k in changed - RESTART_KEYS})
                    waiting = {k: new[k] for k in changed & RESTART_KEYS}
                    if waiting != app.pending_cfg:   # only when something was just changed
                        app.toasts.show("Settings saved", "Video changes start after your recording",
                                        icon=ICON_RECORD, icon_color=RED, ms=4000)
                    app.pending_cfg = waiting
                    app.register_hotkeys()
                elif app._saving or app.recorder._protect:
                    # a clip is still being copied out of the buffer: restarting the capture now
                    # would wipe it. The new settings start the moment it's saved.
                    app.cfg.update({k: new[k] for k in changed - RESTART_KEYS})
                    app.pending_cfg = {k: new[k] for k in changed & RESTART_KEYS}
                    app.register_hotkeys()
                else:
                    app.pending_cfg = {}
                    app.reload()
            else:
                app.cfg.update(new)
                app.register_hotkeys()
        self.enter_main(select="gear")

    # -- input -------------------------------------------------------------------
    def key(self, name):
        if self.closing or self.capturing_key or self.modal:
            return
        if name == "space":
            if self.mode == "viewer" and self.player:
                return self.toggle_pause()
            if self.mode == "trim":
                return self.toggle_trim_pause()   # Space pauses here; only Enter saves
            name = "enter"
        getattr(self, f"key_{self.mode}" if self.mode in ("trim", "settings") else "key_row")(name)

    def key_row(self, name):
        if name == "left":
            self.select((self.sel - 1) % len(self.items))
        elif name == "right":
            self.select((self.sel + 1) % len(self.items))
        elif name == "enter":
            self.activate(self.sel)
        elif name in ("up", "down") and self.mode == "viewer":
            self.flip(-1 if name == "up" else 1)
        elif name.startswith("num") and self.mode != "main":
            self.activate(int(name[3:]))
        elif name == "back":
            {"main": self.close, "clips": lambda: self.enter_main(select="clips"),
             "viewer": self.leave_viewer, "confirm": lambda: self.enter_viewer(self.cap),
             "trimsave": self.back_to_trim}[self.mode]()

    def key_trim(self, name):
        if name in ("left", "right"):
            self.nudge(-1.0 if name == "left" else 1.0)
        elif name in ("up", "down", "tab"):
            self.handle = 1 - self.handle
            self._restart_trim_playback()
            self.redraw()
        elif name == "enter":
            self.enter_trim_save()
        elif name == "back":
            self.enter_viewer(self.cap)

    def key_settings(self, name):
        if self._news is not None:          # What's new is open: Enter or Esc closes it
            if name in ("enter", "back"):
                self.close_news()
            return
        if name in ("up", "down"):
            self.srow = max(0, min(len(self.rows) - 1, self.srow + (-1 if name == "up" else 1)))
            self.draw_settings_card()
        elif name in ("tab", "btab"):
            self.go_tab(self._tab_of(self.srow) + (1 if name == "tab" else -1))
        elif name in ("left", "right"):
            self.change(-1 if name == "left" else 1)
        elif name == "enter":
            self.activate_setting()
        elif name == "delete":
            row = self.rows[self.srow]
            if row.kind == "hotkey" and row.optional:
                self.set_value(row, "")
        elif name == "back":
            self.leave_settings()

    def select(self, i):
        if i != self.sel:
            self.sel = i
            self.redraw()

    def activate(self, i):
        if not self.closing and 0 <= i < len(self.items):
            self.items[i].action()

    def _hit(self, e):
        for i, (x0, y0, x1, y1) in enumerate(self.hits):
            if x0 <= e.x <= x1 and y0 <= e.y <= y1:
                return i
        return None

    def _mouse_move(self, e):
        if self.mode in self.MODES_WITH_ROW:
            i = self._hit(e)
            if i is not None:
                self.select(i)

    def _mouse_down(self, e):
        if self.mode in self.MODES_WITH_ROW:
            i = self._hit(e)
            if i is not None:
                self.activate(i)
        elif self.mode == "trim" and self._hit(e) is not None:
            t = self._timeline_time(e.x)
            if self.mode == "trim":
                self.handle = 0 if abs(t - self.t_in) <= abs(t - self.t_out) else 1
            self._mouse_drag(e)

    def _mouse_drag(self, e):
        if self.mode != "trim":
            return
        t = self._timeline_time(e.x)
        if self.mode == "trim":
            if self.handle == 0:
                self.t_in = max(0.0, min(t, self.t_out - 0.5))
            else:
                self.t_out = min(self.cap.dur, max(t, self.t_in + 0.5))
            self._restart_trim_playback()
        self.redraw()

    # -- actions -----------------------------------------------------------------
    def do_screenshot(self):
        self.keep_shot = True
        self.close()
        self.app.save_screenshot(self.press)

    def do_clip(self, sec):
        self.close()
        self.app.save_clip(self.press, sec)

    def do_record(self):
        self.close()
        self.app.toggle_recording(self.press)

    def do_folder(self):
        self.close(restore_focus=False)   # File Explorer comes to the front instead
        os.startfile(videos_folder(self.app.cfg))

    # -- window --------------------------------------------------------------------
    def _check_focus(self):
        if self.closing or self.modal or self.capturing_key:
            return
        try:
            focused = self.top.focus_get()
        except (KeyError, tk.TclError):
            focused = None
        if focused is None and time.monotonic() - self.opened_at < 1.2:
            # just opened (e.g. from the tray, while the taskbar pop-up is still closing):
            # a brief focus grab by Windows shouldn't close the menu - take focus back
            self._refocus()
            return
        if focused is None:
            fg = user32.GetForegroundWindow()
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
            if pid.value == os.getpid():  # one of Echo's own windows: take focus back, stay open
                self._refocus()
                return
            log.info("menu lost focus, closing")
            self.close(restore_focus=False)

    @staticmethod
    def _echo_in_front():
        """Is one of Echo's own windows (or nothing) in front? If another app has come to the
        front meanwhile (File Explorer, say), handing focus back would only make Windows flash
        the old app's taskbar button."""
        fg = user32.GetForegroundWindow()
        if not fg:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        return pid.value == os.getpid()

    def close(self, restore_focus=True):
        if self.closing:
            return
        if self.mode == "settings":
            self.leave_settings()
        if self.capturing_key:            # was recording new keys for a shortcut: stop listening
            self.capturing_key = None
            self.app.hotkeys_paused = False
        self.closing = True
        self.app.overlay = None
        self.stop_player()
        if not self.keep_shot:  # screenshot not wanted: free it now
            threading.Thread(target=self.press.take_shot, daemon=True).start()
        for w in (self.card, self.scard):
            if w:
                w.destroy()
        self._nav_destroy()
        self.card = self.scard = None

        def finish():
            give_back = restore_focus and self._echo_in_front()   # before the menu's window goes
            self.win.destroy()
            self.bg = None
            self._thumbs.clear()
            self.strip.clear()
            prev = self.press.prev_hwnd
            if give_back and prev and user32.IsWindow(prev):
                user32.SetForegroundWindow(prev)
            self.app.trim_memory()

        self.win.animate((0, self.y0 + self.drop, 0), 150, done=finish)


# ----------------------------------------------------------------------------
# Notifications (top-right): only capture moments and errors
# ----------------------------------------------------------------------------
ICON_VIDEO = ""


def paste_clipped(base, im, x, y):
    """alpha_composite that tolerates images hanging over the edge."""
    x, y = int(x), int(y)
    sx, sy = max(0, -x), max(0, -y)
    w = min(im.width - sx, base.width - max(0, x))
    h = min(im.height - sy, base.height - max(0, y))
    if w > 0 and h > 0:
        base.alpha_composite(im.crop((sx, sy, sx + w, sy + h)), (max(0, x), max(0, y)))


def draw_echo_mark(img, cx, cy, dia, phase, s):
    """Echo's mark, animated: a white dot sending out rings that grow and fade, like an echo."""
    size = int(dia * 1.4)
    ss = 4
    S = size * ss
    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    c = S / 2
    for k in range(3):
        p = (phase + k / 3) % 1.0
        r = S * (0.13 + 0.33 * p)
        a = int(240 * (1 - p) ** 1.7)
        w = max(1, int(S * 0.034 * (1 - 0.45 * p)))
        d.ellipse((c - r, c - r, c + r, c + r), outline=acc(a), width=w)
    r = S * 0.115
    d.ellipse((c - r, c - r, c + r, c + r), fill=acc())
    g = glow_sprite(int(dia * 0.5))
    paste_clipped(img, g, cx - g.width // 2, cy - g.height // 2)
    paste_clipped(img, layer.resize((size, size), Image.LANCZOS), cx - size // 2, cy - size // 2)


def progress_ring(dia, frac, s):
    """A ring the size of the notice's circle, filled clockwise from the top to `frac` (0-1)."""
    ss = 4
    S = dia * ss
    ring = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(ring)
    w = max(ss, int(3.2 * s * ss))
    box = (w // 2, w // 2, S - w // 2 - 1, S - w // 2 - 1)
    d.ellipse(box, outline=fg(46), width=w)
    frac = max(0.0, min(1.0, frac))
    if frac > 0:
        d.arc(box, -90, -90 + 360 * frac, fill=acc(), width=w)
        if frac < 1:     # round ends
            r, c = (S - w) / 2, S / 2
            for ang in (-90, -90 + 360 * frac):
                a = math.radians(ang)
                x, y = c + r * math.cos(a), c + r * math.sin(a)
                d.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=acc())
    return ring.resize((dia, dia), Image.LANCZOS)


def render_toast(s, title, sub="", icon=None, icon_color=None, busy=False, progress=None, phase=0.0):
    """A capsule in the menu's style: glowing white circle with the icon, then the text.
    With `progress` (0-1) the circle becomes a ring that fills up, for downloads."""
    tf, sf = ui_font("semibold", 18 * s), ui_font("regular", 14.5 * s)
    h, dia = int(76 * s), int(50 * s)
    padl, gap, padr = int(13 * s), int(16 * s), int(32 * s)
    maxw = int(420 * s)
    title = ellipsize(title, tf, maxw)
    sub = ellipsize(sub, sf, maxw) if sub else ""
    tw = max(tf.getlength(title), sf.getlength(sub) if sub else 0)
    w = max(int(260 * s), int(padl + dia + gap + tw + padr))
    blur = max(2, int(10 * s))
    m = blur * 3
    img = Image.new("RGBA", (w + 2 * m, h + 2 * m), (0, 0, 0, 0))
    img.alpha_composite(shadow_sprite(w, h, h / 2, blur, 150), (0, int(6 * s)))
    img.alpha_composite(rrect(w, h, h / 2, bgc("panel", 242), fg(30), max(1, round(s))), (m, m))
    d = BlendDraw(img)
    cx, cy = m + padl + dia // 2, m + h // 2
    if icon == "echo":
        draw_echo_mark(img, cx, cy, dia, phase, s)
    elif progress is not None:
        # as bright as every other notice: the white circle, with the progress ring around it
        rd = dia + int(16 * s)
        g = glow_sprite(dia)
        paste_clipped(img, g, cx - g.width // 2, cy - g.height // 2)
        img.alpha_composite(progress_ring(rd, progress, s), (cx - rd // 2, cy - rd // 2))
        img.alpha_composite(rrect(dia, dia, dia / 2, acc()), (cx - dia // 2, cy - dia // 2))
        col = icon_color or on_acc()
    elif busy:
        img.alpha_composite(rrect(dia, dia, dia / 2, fg(24), fg(80), max(1, round(1.5 * s))),
                            (cx - dia // 2, cy - dia // 2))
        col = icon_color or fg()
    else:
        g = glow_sprite(dia)
        paste_clipped(img, g, cx - g.width // 2, cy - g.height // 2)
        img.alpha_composite(rrect(dia, dia, dia / 2, acc()), (cx - dia // 2, cy - dia // 2))
        col = icon_color or on_acc()
    if icon != "echo":
        draw_centered(d, cx, cy, icon or ICON_CAMERA, ui_font("icons", 20 * s), col)
    tx = m + padl + dia + gap
    if sub:
        d.text((tx, cy - int(2 * s)), title, font=tf, fill=fg(), anchor="ls")
        d.text((tx, cy + int(7 * s)), sub, font=sf, fill=fg(160), anchor="lt")
    else:
        d.text((tx, cy), title, font=tf, fill=fg(), anchor="lm")
    return img, m


class Toast:
    def __init__(self, mgr):
        self.mgr = mgr
        self.win = LayeredWindow(mgr.app.root, activate=False)
        self.win.top.bind("<Button-1>", self._click)
        self.on_click = None
        self._timer = None
        self.shown = False
        self.closing = False
        self.img, self.m = None, 0

    def set(self, title, sub="", icon=None, icon_color=None, busy=False, ms=4000, on_click=None, progress=None, **_):
        if self.closing:  # it was dismissed meanwhile: show the update as a fresh notice
            return self.mgr.show(title, sub, icon=icon, icon_color=icon_color, busy=busy, ms=ms, on_click=on_click,
                                 progress=progress)
        self.on_click = on_click
        self._args = (title, sub, icon, icon_color, busy, progress)
        self.img, self.m = render_toast(self.mgr.app.scale, title, sub, icon, icon_color, busy, progress)
        if icon == "echo" and not getattr(self, "_anim_on", False):
            self._anim_on, self._t0 = True, time.monotonic()
            self.win.top.after(40, self._animate)
        if self.shown:
            self.win.draw(self.img)
        if self._timer:
            self.win.top.after_cancel(self._timer)
        self._timer = self.win.top.after(ms, self.dismiss) if ms else None
        self.mgr.layout()
        return self

    def _animate(self):
        """Redraw the Echo mark ~25 times a second while the notice is up."""
        if self.closing or not self.win.alive:
            return
        phase = ((time.monotonic() - self._t0) / 1.8) % 1.0
        self.img, self.m = render_toast(self.mgr.app.scale, *self._args, phase=phase)
        if self.shown:
            self.win.draw(self.img)
        self.win.top.after(40, self._animate)

    def _click(self, e):
        if self.on_click:
            self.on_click()
        self.dismiss()

    def dismiss(self):
        if self.closing:
            return
        self.closing = True
        self.img = None
        if self._timer:          # closed early: its own timer must not fire after the window is gone
            try:
                self.win.top.after_cancel(self._timer)
            except Exception:
                pass
            self._timer = None

        def gone():
            self.win.destroy()
            self.mgr.remove(self)

        self.win.animate((self.win.x, self.win.y - int(20 * self.mgr.app.scale), 0), 200, done=gone)


def render_update_card(s, info, current, hover=None):
    """The update notice, opened up: what's new in the version on offer, then Later / Update now.
    Returns (image, margin, {"later": box, "update": box}) with boxes in image pixels."""
    W = int(440 * s)
    pad = int(24 * s)
    tf, sf = ui_font("semibold", 18 * s), ui_font("regular", 14.5 * s)
    hf, bf = ui_font("semibold", 12.5 * s), ui_font("regular", 14.5 * s)
    btf = ui_font("semibold", 15 * s)
    line_h, gap = int(21 * s), int(7 * s)
    dia = int(44 * s)
    textw = W - 2 * pad - int(18 * s)
    items, used, MAXL = [], 0, 11
    changes = list(info.get("changes") or []) or ["Fixes and improvements."]
    for i, c in enumerate(changes):
        lines = wrap_text(c, bf, textw, 3)
        if used + len(lines) > MAXL:
            items.append(["\u2026and more"])
            break
        items.append(lines)
        used += len(lines)
    body_h = sum(len(l) * line_h for l in items) + gap * (len(items) - 1)
    head_h, btn_h = dia, int(42 * s)
    H = pad + head_h + int(20 * s) + int(1 * s) + int(18 * s) + int(18 * s) + int(10 * s) + body_h + int(24 * s) + btn_h + pad
    blur = max(2, int(12 * s))
    m = blur * 3
    img = Image.new("RGBA", (W + 2 * m, H + 2 * m), (0, 0, 0, 0))
    img.alpha_composite(shadow_sprite(W, H, int(22 * s), blur, 160), (0, int(6 * s)))
    img.alpha_composite(rrect(W, H, int(22 * s), bgc("panel", 246), fg(30), max(1, round(s))), (m, m))
    d = BlendDraw(img)
    x0, y = m + pad, m + pad
    # heading: the update icon in its glowing circle, the new version and what you have now
    cx, cy = x0 + dia // 2, y + dia // 2
    g = glow_sprite(dia)
    paste_clipped(img, g, cx - g.width // 2, cy - g.height // 2)
    img.alpha_composite(rrect(dia, dia, dia / 2, acc()), (cx - dia // 2, cy - dia // 2))
    draw_centered(d, cx, cy, ICON_UPDATE, ui_font("icons", 18 * s), on_acc())
    tx = x0 + dia + int(14 * s)
    size = info.get("size")
    sub = f"You have {current}" + (f"  \u00B7  {size / 1e6:.0f} MB download" if size else "")
    title = f"Echo {info['version']} is available"
    d.text((tx, cy - int(2 * s)), ellipsize(title, tf, W - pad - (tx - m)),
           font=tf, fill=fg(), anchor="ls")
    d.text((tx, cy + int(5 * s)), ellipsize(sub, sf, W - pad - (tx - m)), font=sf, fill=fg(160), anchor="lt")
    y += head_h + int(20 * s)
    img.alpha_composite(Image.new("RGBA", (W - 2 * pad, max(1, round(s))), fg(30)), (x0, y))
    y += int(1 * s) + int(18 * s)
    d.text((x0, y + int(9 * s)), "WHAT'S NEW", font=hf, fill=fg(140), anchor="lm")
    y += int(18 * s) + int(10 * s)
    for lines in items:
        more = lines == ["\u2026and more"]
        if not more:
            r = int(3 * s)
            bx, by = x0 + int(4 * s), y + line_h // 2
            d.ellipse((bx - r, by - r, bx + r, by + r), fill=fg(200))
        for k, ln in enumerate(lines):
            d.text((x0 + int(18 * s), y + k * line_h + line_h // 2), ln, font=bf,
                   fill=fg(140 if more else 225), anchor="lm")
        y += len(lines) * line_h + gap
    y += int(24 * s) - gap
    # buttons: Later (quiet) and Update now (white, like the menu's selected item)
    bw_l, bw_u = int(110 * s), int(170 * s)
    ux = m + W - pad - bw_u
    lx = ux - int(10 * s) - bw_l
    boxes = {"later": (lx, y, lx + bw_l, y + btn_h), "update": (ux, y, ux + bw_u, y + btn_h)}
    hl = hover == "later"
    img.alpha_composite(rrect(bw_l, btn_h, btn_h / 2, fg(34 if hl else 16), fg(60),
                              max(1, round(s))), (lx, y))
    draw_centered(d, lx + bw_l / 2, y + btn_h / 2, "Later", btf, fg(255 if hl else 210))
    img.alpha_composite(rrect(bw_u, btn_h, btn_h / 2, acc() if hover == "update" else acc(232)), (ux, y))
    draw_centered(d, ux + bw_u / 2, y + btn_h / 2, "Update now", btf, on_acc())
    return img, m, boxes


class UpdateCard(Toast):
    """What clicking the "Echo … is available" notice opens: the changes, Later and Update now.
    It stays until you pick one (no timer)."""

    def __init__(self, mgr, info):
        super().__init__(mgr)
        self.info, self.hover, self.boxes = info, None, {}
        self.as_toast = False      # after "Update now" it becomes the download notice
        self._morph = None         # the latest notice asked for while shrinking
        self.win.top.bind("<Motion>", self._motion)
        self.win.top.bind("<Leave>", lambda e: self._set_hover(None))
        self._render()

    def _render(self):
        self.img, self.m, self.boxes = render_update_card(self.mgr.app.scale, self.info, APP_VERSION, self.hover)

    def set(self, *a, **k):
        if not self.as_toast:   # (the card's text never changes)
            return self
        if self._morph is not None:     # still shrinking: show this once it's done
            self._morph = (a, k)
            return self
        return Toast.set(self, *a, **k)

    def shrink_to_toast(self, *a, **k):
        """Turn the card into an ordinary notice (`a`, `k` as for set), shrinking into it."""
        self.as_toast, self.boxes, self.hover = True, {}, None
        self.win.top.config(cursor="")
        if not self.shown or self.closing:
            return Toast.set(self, *a, **k)
        s = self.mgr.app.scale
        self._morph = (a, k)
        cm, cw, ch = self.m, self.img.width - 2 * self.m, self.img.height - 2 * self.m
        right, top = self.win.x + cm + cw, self.win.y + cm
        goal, gm = render_toast(s, *a[:2], icon=k.get("icon"), icon_color=k.get("icon_color"),
                                busy=k.get("busy", False), progress=k.get("progress"))
        tw, th = goal.width - 2 * gm, goal.height - 2 * gm
        self.img, self.m = goal, gm      # its size from now on, for laying out the other notices
        # Each frame must be quick to draw (a slow first frame made the shrinking stutter): the
        # notice's own shadow is stretched to size, and the shape is drawn without smoothing
        # (invisible while it moves; the finished notice is drawn smooth).
        blur = max(2, int(10 * s))
        m = blur * 3
        shadow = shadow_sprite(tw, th, int(th / 2), blur, 150)
        fill, edge, ew = bgc("panel", 244), fg(30), max(1, round(s))
        start, DUR = time.perf_counter(), 0.18

        def frame():
            if self.closing or not self.win.alive:
                return
            k = (time.perf_counter() - start) / DUR      # by the clock: a slow frame can't drag it out
            if k >= 1:
                pa, pk = self._morph
                self._morph = None
                Toast.set(self, *pa, **pk)   # the last frame is already exactly where the notice sits
                return   # (set() lays out the notices below it, which move up into the space)
            if self.win._anim:                 # the shrinking places this window itself
                self.win.top.after_cancel(self.win._anim)
                self.win._anim = None
                self.win._release_fine()
            f = 1 - (1 - k) ** 3               # ease out
            w, h = int(cw + (tw - cw) * f), int(ch + (th - ch) * f)
            r = 22 * s + (h / 2 - 22 * s) * f
            im = Image.new("RGBA", (w + 2 * m, h + 2 * m), (0, 0, 0, 0))
            im.alpha_composite(shadow.resize((w + 2 * m, h + 2 * m), Image.BILINEAR), (0, int(6 * s)))
            d = BlendDraw(im)
            d.rounded_rectangle((m, m, m + w - 1, m + h - 1), radius=int(r), fill=fill, outline=edge, width=ew)
            if f > 0.88:      # the notice's own content fades in once the shape has nearly arrived
                c = goal.crop((gm, gm, gm + min(w, tw), gm + min(h, th)))
                c.putalpha(c.getchannel("A").point(lambda v: int(v * (f - 0.88) / 0.12)))
                im.alpha_composite(c, (m, m))
            self.win.draw(im, right - w - m, top - m, 255)
            self.win.top.after(8, frame)
        frame()
        return self

    def _at(self, e):
        return next((name for name, (x0, y0, x1, y1) in self.boxes.items()
                     if x0 <= e.x <= x1 and y0 <= e.y <= y1), None)

    def _set_hover(self, name):
        if name != self.hover and not self.closing and not self.as_toast:
            self.hover = name
            self.win.top.config(cursor="hand2" if name else "")
            self._render()
            if self.shown:
                self.win.draw(self.img)

    def _motion(self, e):
        self._set_hover(self._at(e))

    def _click(self, e):
        if self.as_toast:
            return Toast._click(self, e)
        what = self._at(e)
        if what == "update":
            self.mgr.app.install_update(card=self)
        elif what == "later":
            self.dismiss()


class RecPill:
    """The small "● REC 0:12" capsule in the top-right corner while recording."""

    def __init__(self, mgr, start):
        self.mgr, self.start = mgr, start
        self.win = LayeredWindow(mgr.app.root, activate=False)
        self.m = 0
        self.height = 0
        self._tick()

    def _tick(self):
        if not self.win.alive:
            return
        s = self.mgr.app.scale
        f = ui_font("semibold", 15 * s)
        text = f"REC   {clock(time.time() - self.start)}"
        h = int(44 * s)
        w = int(54 * s) + int(f.getlength("REC   0:00:00"))
        blur = max(2, int(8 * s))
        m = self.m = blur * 3
        img = Image.new("RGBA", (w + 2 * m, h + 2 * m), (0, 0, 0, 0))
        img.alpha_composite(shadow_sprite(w, h, h / 2, blur, 130), (0, int(4 * s)))
        img.alpha_composite(rrect(w, h, h / 2, bgc("panel", 242), fg(30), max(1, round(s))), (m, m))
        dot = int(12 * s)
        dx, dy = m + int(20 * s), m + (h - dot) // 2
        g = glow_sprite(dot)
        paste_clipped(img, g, dx + dot // 2 - g.width // 2, dy + dot // 2 - g.height // 2)
        img.alpha_composite(rrect(dot, dot, dot / 2, RED), (dx, dy))
        BlendDraw(img).text((m + int(42 * s), m + h / 2), text, font=f, fill=fg(), anchor="lm")
        self.height = h
        sw = self.mgr.app.root.winfo_screenwidth()
        x, y = sw - int(28 * s) - w - m, int(28 * s) - m
        first = self.win.alpha == 0
        self.win.draw(img, x, y - (int(16 * s) if first else 0), 0 if first else 255)
        if first:
            self.win.animate((x, y, 255), 220)
        self.win.top.after(1000, self._tick)

    def destroy(self):
        self.win.destroy()


class Toasts:
    def __init__(self, app):
        self.app = app
        self.items = []
        self.rec = None

    def show(self, title, sub="", **kw):
        t = Toast(self)
        self.items.append(t)
        return t.set(title, sub, **kw)

    def show_update(self, info):
        """Open the update card (one at a time); the "is available" notice makes way for it."""
        for t in list(self.items):
            if isinstance(t, UpdateCard) and not t.closing and not t.as_toast:
                return t
            if getattr(t, "on_click", None) == self.app.open_update_card:
                t.dismiss()
        t = UpdateCard(self, info)
        self.items.append(t)
        self.layout()
        return t

    def remove(self, t):
        if t in self.items:
            self.items.remove(t)
            self.layout()

    def _keep_on_top(self):
        """Borderless games are always-on-top windows too, and jump in front whenever they're
        clicked or come back: while notices show, keep putting them back in front."""
        self._on_top_id = None
        wins = [t.win for t in self.items if not t.closing and t.win.alive]
        if self.rec and self.rec.win.alive:
            wins.append(self.rec.win)
        if not wins:
            return
        for w in wins:
            raise_above(w.hwnd)
        self._on_top_id = self.app.root.after(250, self._keep_on_top)

    def layout(self):
        if not getattr(self, "_on_top_id", None):
            self._keep_on_top()
        s = self.app.scale
        sw = self.app.root.winfo_screenwidth()
        y = int(28 * s)
        if self.rec:
            y += self.rec.height + int(12 * s)
        for t in self.items:
            if t.closing or t.img is None:
                continue
            w, h = t.img.size
            x, ty = sw - int(28 * s) - (w - t.m), y - t.m
            if not t.shown:
                t.shown = True
                t.win.draw(t.img, x, ty - int(22 * s), 0)  # slides down into place
                t.win.animate((x, ty, 255), 260)
            elif (t.win.x, t.win.y) != (x, ty):
                t.win.animate((x, ty, 255), 180)
            y += h - 2 * t.m + int(12 * s)

    def set_recording(self, start):
        if self.rec:
            self.rec.destroy()
            self.rec = None
        if start is not None:
            self.rec = RecPill(self, start)
        self.layout()


ICON_UPDATE = "\uE896"
ICON_NEWS = "\uE946"      # an "i" in a circle


class TrayMenu:
    """Echo's own right-click menu for the tray icon, in the overlay's style (the Windows one is
    plain white). Opens at the mouse, closes when you click elsewhere or press Esc."""

    def __init__(self, app):
        self.app, s = app, app.scale
        self.s = s
        self.items = [("\uE700", "Open Echo menu", app.pretty_hotkey(), app.tray_open_menu),
                      (ICON_FOLDER, "Open captures folder", "", app.tray_open_folder),
                      (ICON_GEAR, "Settings", "", app.tray_open_settings),
                      ("\uE895", "Check for updates", "", app.tray_check_updates),
                      (ICON_NEWS, "What's new", "", app.tray_whats_new),
                      ("\uEB51", "Support Echo on Ko-fi", "", app.tray_support),
                      ("\uE7E8", "Quit Echo", "", app.quit)]
        if app.update_info:     # a newer version is already known: offer it instead of checking again
            self.items[3] = (ICON_UPDATE, f"Update to Echo {app.update_info['version']}", "", app.open_update_card)
        if app.cfg.get("capture_mode") == "games" and app.last_app:
            _, _, game, name = app.last_app
            name = name if len(name) <= 14 else name[:13].rstrip(" :-") + "…"   # keep "as a game" visible
            self.items.insert(1, ("\uE7FC", f"Don't count {name} as a game" if game else f"Count {name} as a game", "",
                                  app.tray_toggle_game))
        self.sel = -1
        self.closing = False
        self.W = int((272 if any(it[3] == app.tray_toggle_game for it in self.items) else 236) * s)
        self.head, self.row_h, self.pad = int(56 * s), int(34 * s), int(6 * s)
        self.H = self.head + len(self.items) * self.row_h + self.pad * 2 + int(6 * s)
        self.m = max(2, int(8 * s)) * 3
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        sw, sh = app.root.winfo_screenwidth(), app.root.winfo_screenheight()
        x = min(max(int(8 * s), pt.x - self.W), sw - self.W - int(8 * s))
        y = min(max(int(8 * s), pt.y - self.H - int(6 * s)), sh - self.H - int(8 * s))
        self.x, self.y = x - self.m, y - self.m
        self.win = LayeredWindow(app.root, activate=True)
        top = self.win.top
        top.bind("<Motion>", self._motion)
        top.bind("<Leave>", lambda e: self._hover(-1))
        top.bind("<Button-1>", self._click)
        top.bind("<Up>", lambda e: self._hover((self.sel - 1) % len(self.items)))
        top.bind("<Down>", lambda e: self._hover((self.sel + 1) % len(self.items)))
        top.bind("<Return>", lambda e: self._run(self.sel))
        top.bind("<Escape>", lambda e: self.close())
        self.win.draw(self.render(), self.x, self.y + int(10 * s), 0)
        self.win.sync()
        force_foreground(self.win.hwnd)
        top.focus_force()
        self.win.animate((self.x, self.y, 255), 160)
        # Right after a tray click the taskbar takes focus back, so this menu must not close
        # on losing focus (that made it vanish before you could click anything). Instead it
        # closes on a click anywhere outside it, Esc, or picking an item - like Windows' menus.
        self._opened = time.monotonic()
        self._buttons_were_down = True
        top.after(60, self._watch_outside_clicks)

    def _status(self):
        rec = self.app.recorder
        if rec.status.startswith("error"):
            return AMBER, "Capture isn't running"
        if rec.rec_start:
            return RED, f"Recording  {clock(time.time() - rec.rec_start)}"
        if not self.app.capturing:
            return WAITING, "Waiting for a game"
        return GREEN, f"Capturing \u00B7 last {say_length(self.app.cfg['buffer_minutes'] * 60)}"

    def render(self):
        s, m = self.s, self.m
        img = Image.new("RGBA", (self.W + 2 * m, self.H + 2 * m), (0, 0, 0, 0))
        img.alpha_composite(shadow_sprite(self.W, self.H, 14 * s, m // 3, 160), (0, int(5 * s)))
        img.alpha_composite(rrect(self.W, self.H, 14 * s, bgc("panel", 246), fg(30), max(1, round(s))), (m, m))
        d = BlendDraw(img)
        # header: the Echo mark, name and what Echo is doing right now
        ic = int(26 * s)
        hx, hy = m + int(13 * s), m + int(15 * s)
        img.alpha_composite(echo_icon(ic), (hx, hy))
        tx = hx + ic + int(10 * s)
        d.text((tx, hy), "Echo", font=ui_font("semibold", 13.5 * s), fill=fg(), anchor="lt")
        color, text = self._status()
        dot = int(6 * s)
        sf = ui_font("regular", 11 * s)
        img.alpha_composite(rrect(dot, dot, dot / 2, color), (tx, hy + int(21 * s)))
        d.text((tx + dot + int(6 * s), hy + int(18 * s)), ellipsize(text, sf, self.W - (tx - m) - int(12 * s) - dot),
               font=sf, fill=fg(150), anchor="lt")
        img.alpha_composite(Image.new("RGBA", (self.W - int(24 * s), max(1, round(s))), fg(30)),
                            (m + int(12 * s), m + self.head))     # (blended: not punched through)
        # items
        self.rows = []
        y = m + self.head + self.pad + int(2 * s)
        for i, (glyph, label, hint, _) in enumerate(self.items):
            on = i == self.sel
            x0, x1 = m + self.pad, m + self.W - self.pad
            if on:
                img.alpha_composite(rrect(x1 - x0, self.row_h - int(4 * s), 9 * s, acc()), (x0, y + int(2 * s)))
            col = on_acc() if on else fg()
            cy = y + self.row_h // 2
            danger = label.startswith("Quit")
            draw_centered(d, x0 + int(18 * s), cy, glyph, ui_font("icons", 12 * s),
                          (RED if danger and not on else col))
            lf = ui_font("regular", 12.5 * s)
            d.text((x0 + int(36 * s), cy), ellipsize(label, lf, x1 - x0 - int(48 * s)), font=lf, fill=col, anchor="lm")
            if hint:
                d.text((x1 - int(10 * s), cy), hint, font=ui_font("regular", 10.5 * s),
                       fill=on_acc(150) if on else fg(110), anchor="rm")
            self.rows.append((y - m, y - m + self.row_h))
            y += self.row_h
        return img

    def _row_at(self, e):
        y = e.y - self.m
        for i, (y0, y1) in enumerate(self.rows):
            if y0 <= y < y1 and self.m <= e.x <= self.m + self.W:
                return i
        return -1

    def _hover(self, i):
        if i != self.sel and not self.closing:
            self.sel = i
            self.win.draw(self.render())

    def _motion(self, e):
        self._hover(self._row_at(e))

    def _click(self, e):
        i = self._row_at(e)
        if i >= 0:
            self._run(i)

    def _run(self, i):
        if 0 <= i < len(self.items) and not self.closing:
            log.info("tray menu: %s", self.items[i][1])
            action = self.items[i][3]
            # wait until this menu has fully disappeared: if the Echo menu opened while this one
            # was still fading out, Windows would move focus away and close it again at once
            self.close(then=lambda: self.app.root.after(60, action))

    def _watch_outside_clicks(self):
        if self.closing or not self.win.alive:
            return
        down = any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x01, 0x02, 0x04))
        if down and not self._buttons_were_down and time.monotonic() - self._opened > 0.25:
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            inside = (self.x + self.m <= pt.x <= self.x + self.m + self.W and
                      self.y + self.m <= pt.y <= self.y + self.m + self.H)
            if not inside:
                self.close()
                return
        self._buttons_were_down = down
        self.win.top.after(40, self._watch_outside_clicks)

    def close(self, then=None):
        if self.closing:
            return
        self.closing = True
        if self.app.tray_menu is self:
            self.app.tray_menu = None

        def gone():
            self.win.destroy()
            if then:
                then()

        self.win.animate((self.x, self.y + int(8 * self.s), 0), 110, done=gone)


class App:
    def __init__(self):
        self.cfg = load_config()
        set_theme(self.cfg.get("menu_style", "classic"))
        self.q = queue.Queue()
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_TITLE)
        self.scale = self.root.winfo_fpixels("1i") / 96.0
        self.overlay = None
        self.toasts = Toasts(self)
        self.recorder = None
        self.capturing = False       # False while waiting for a game ("Only while gaming")
        self._stopping = False
        self.pending_cfg = {}        # settings that wait for the recording to end
        self._saving = 0             # saves reading the buffer right now (capture must not pause)
        self.last_app = None         # (exe name, path, counts as a game, nice name) of the last app in front
        self._game_streak, self._last_game = 0, 0.0
        self.tray = None
        self.update_info = None     # the newer version on offer, once a check has found one
        refresh_mic_names()         # ready before Settings is first opened
        self._updating = False
        self._hello = None          # the "Echo is capturing" notice
        self._started = threading.Event()

        ff = find_ffmpeg(self.cfg["ffmpeg"])
        if not ff:
            messagebox.showerror(APP_TITLE, "ffmpeg was not found.\n\nInstall it with:\n"
                                            "winget install Gyan.FFmpeg\n\nthen start Echo again.")
            sys.exit(1)
        self.ffmpeg = ff
        self.gallery = media.Gallery(ff, lambda: [videos_folder(self.cfg)],
                                     lambda: self.post(self._gallery_changed))
        if self.cfg.get("capture_mode") == "games":
            self._idle_recorder()
            # a buffer left behind (Echo was closed by force): clear it now, not when a game starts
            threading.Thread(target=shutil.rmtree, args=(BUFFER_ROOT, True), daemon=True).start()
        else:
            self.start_recorder()
        self.register_hotkeys()
        self.start_tray()
        threading.Thread(target=self._watch_games, daemon=True, name="games").start()
        self.root.after(60, self._pump)
        self.root.after(1500, self._check_started)
        self.root.after(800, self._give_back_focus)
        self.root.after(5000, self._warm_menu)
        self._start_update_checks()

    def _warm_menu(self):
        """Draw the menu style's backdrop ahead of time (in the background, once Echo has settled),
        so even the first time the menu opens it doesn't wait for it."""
        if not T.get("lines"):
            return
        w, h, s, key = self.root.winfo_screenwidth(), int(408 * self.scale), self.scale, T["key"]

        def work():
            stub = types.SimpleNamespace(s=s, W=w, H=h)
            stub._make_lines = lambda: Overlay._make_lines(stub)
            try:
                Overlay._lines(stub)
                if T["key"] != key:       # the style changed meanwhile: that drawing is the old one
                    with _sprites_lock:
                        _sprites.pop(("lines", w, h, s, key), None)
            except Exception:
                log.exception("couldn't draw the menu backdrop ahead")
        threading.Thread(target=work, daemon=True, name="warm-menu").start()

    # -- plumbing ------------------------------------------------------------
    def post(self, fn, *args):
        self.q.put((fn, args))

    def _pump(self):
        try:
            while True:
                fn, args = self.q.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    log.exception("UI task failed")
        except queue.Empty:
            pass
        self.root.after(60, self._pump)

    def trim_memory(self, delay_ms=1500):
        """Free what the menu used and return idle pages to Windows, so Echo stays small."""
        def go():
            import gc
            gc.collect()
            try:
                k32 = ctypes.windll.kernel32
                k32.GetCurrentProcess.restype = wintypes.HANDLE
                k32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
                k32.SetProcessWorkingSetSize(k32.GetCurrentProcess(), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
            except Exception:
                pass
        self.root.after(delay_ms, go)

    def _gallery_changed(self):
        if self.overlay:
            self.overlay.gallery_changed()

    def start_recorder(self):
        self.recorder = Recorder(self.cfg, self.ffmpeg)
        self.recorder.start()
        self.capturing = True

    def _idle_recorder(self):
        """Not capturing: a recorder that was never started (it has nothing to save)."""
        self.recorder = Recorder(self.cfg, self.ffmpeg)
        self.recorder.status = "waiting"
        self.capturing = False

    # -- "Only while gaming" ---------------------------------------------------
    def _watch_games(self):
        """Once a second: which app is in front, and is it a game?"""
        me, names = os.getpid(), {}
        while True:
            time.sleep(1)
            try:
                hwnd = user32.GetForegroundWindow()
                pid, path = window_exe(hwnd)
                if pid == me:   # Echo's own window (menu, Settings): only apply Always / Only while gaming
                    self.post(self._apply_capture_mode)
                    continue
                if not path:   # a protected game (anti-cheat) won't say what it is: go by its window
                    self.post(self._game_tick, ("", "", covers_screen(hwnd), ""), pid)
                    continue
                stem = Path(path).stem.lower()
                if stem not in names:
                    names[stem] = name_from(path)
                self.post(self._game_tick, (stem, path, is_game(path, hwnd, self.cfg), names[stem]), pid)
            except Exception:
                log.exception("game check failed")
                time.sleep(10)

    def _apply_capture_mode(self):
        if self.cfg.get("capture_mode") != "games" and not self.capturing and not self._stopping:
            log.info("capture starts (always on)")
            self.start_recorder()

    def _game_tick(self, info, pid=None):
        now = time.monotonic()
        stem, _, game, _ = info
        if stem not in DESKTOP_EXES:
            self.last_app = info
        if game:
            if self._game_streak == 0 or pid != getattr(self, "_game_pid", None):
                log.info("game in front: %s (pid %s)", stem or "(protected)", pid)
            self._game_streak += 1
            self._last_game = now
            self._game_pid = pid
        else:
            if self._game_streak:
                log.info("game left the front (now %s)", stem or "?")
            self._game_streak = 0
        # Quit to desktop: the game is gone, so stop now. Alt-tab (the game still runs): keep
        # capturing for 30 seconds, so coming straight back doesn't lose the buffer.
        gone = (not game and self.capturing and getattr(self, "_game_pid", None)
                and not process_alive(self._game_pid))
        if gone:
            log.info("the game closed (pid %s)", self._game_pid)
            self._game_pid = None
            self._last_game = 0.0
        rec = self.recorder
        want = (self.cfg.get("capture_mode") != "games" or rec.rec_start is not None
                or self._game_streak >= 2                                   # a game for 2 seconds
                or (self.capturing and now - self._last_game < 30))         # a quick alt-tab keeps it
        if want and not self.capturing and not self._stopping:
            log.info("capture starts (%s)", stem if game else "always on")
            self.start_recorder()
        elif not want and self.capturing and not self.overlay and not rec._protect and not self._saving:
            self._stop_capture()

    def _stop_capture(self):
        """No game (closed, or not in front for 30 s): stop capturing and empty the buffer."""
        log.info("capture paused")
        rec, self._stopping = self.recorder, True
        self._idle_recorder()

        def work():
            try:
                rec.stop()
                shutil.rmtree(BUFFER_ROOT, ignore_errors=True)
            finally:
                self._stopping = False
        threading.Thread(target=work, daemon=True, name="pause").start()

    def nothing_to_save(self):
        self.toasts.show("Nothing to save yet", "Echo keeps gameplay only while you play a game.",
                         icon=ICON_HISTORY, ms=4500)

    def tray_toggle_game(self):
        if not self.last_app:
            return
        stem, path, game, name = self.last_app
        yes = {a.lower() for a in self.cfg.get("game_apps", [])} - {stem}
        no = {a.lower() for a in self.cfg.get("not_game_apps", [])} - {stem}
        (no if game else yes).add(stem)
        self.cfg["game_apps"], self.cfg["not_game_apps"] = sorted(yes), sorted(no)
        save_config(self.cfg)
        self.last_app = (stem, path, not game, name)
        log.info("%s is %s a game (set by the user)", stem, "not" if game else "now")
        self.toasts.show(f"{name} isn't a game" if game else f"{name} counts as a game",
                         "Echo won't capture while it's in front." if game else
                         "Echo captures while it's in front.", icon="\uE7FC", ms=4000)

    def _give_back_focus(self):
        """Windows can hand the foreground to Echo's hidden main window when Echo starts: typing
        would then go nowhere. Give it to the app on top instead (like Alt+Tab would)."""
        fg = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        if not fg or pid.value != os.getpid() or user32.IsWindowVisible(fg):
            return
        h = user32.GetTopWindow(None)
        while h:
            user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            ex = user32.GetWindowLongPtrW(h, -20)
            if (pid.value != os.getpid() and user32.IsWindowVisible(h) and not user32.IsIconic(h)
                    and not ex & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) and user32.GetWindowTextLengthW(h)):
                user32.SetForegroundWindow(h)
                log.info("gave the foreground back to %s", window_exe(h)[1] or h)
                return
            h = user32.GetWindow(h, 2)   # GW_HWNDNEXT

    def _check_started(self, tries=0):
        """Tell the user once recording has really begun (or that it couldn't)."""
        st = self.recorder.status
        if st == "waiting":
            self._hello = self.toasts.show("Echo is ready", "It starts capturing when you play a game",
                                           icon="echo", ms=5500)
            self._started.set()
        elif st.startswith("error"):
            self._hello = self.toasts.show("Capture isn't running", st[7:], icon=ICON_ERROR, icon_color=RED,
                                           ms=10000)
            self._started.set()
        elif st == "recording" and self.recorder.segments():
            self._hello = self.toasts.show("Echo is capturing", f"Press {self.pretty_hotkey()} to open the menu",
                                           icon="echo", ms=5500)
            self._started.set()
        elif tries < 60:
            self.root.after(500, lambda: self._check_started(tries + 1))
        else:
            self._started.set()

    def register_hotkeys(self):
        import keyboard
        for h in getattr(self, "_hotkeys", []):
            try:
                keyboard.remove_hotkey(h)
            except (KeyError, ValueError):
                pass
        self._hotkeys = []
        self._menu_hk_active = None      # the keys really in use, when they differ from the chosen ones
        if getattr(self, "_hk_retry", None):
            self.root.after_cancel(self._hk_retry)
            self._hk_retry = None
        sec = int(self.cfg.get("quick_clip_seconds", 60))
        wanted = [("menu_hotkey", self._hotkey_menu),
                  ("screenshot_hotkey", lambda: self._spawn(lambda p: self.post(self.save_screenshot, p))),
                  ("quick_clip_hotkey", lambda: self._spawn(lambda p: self.post(self.save_clip, p, sec)))]
        if getattr(self, "_syshk", None) is None:
            self._syshk = SystemHotkeys()
        plan = [(key, self.cfg.get(key), fn) for key, fn in wanted if self.cfg.get(key)]
        refused = set(self._syshk.start([(hk, fn) for _, hk, fn in plan]))
        if refused:
            log.info("Windows didn't take %s: using the keyboard hook for those", sorted(refused))
        for key, hk, fn in plan:
            if hk not in refused:
                continue
            try:
                self._hotkeys.append(keyboard.add_hotkey(hk, fn))
            except Exception as ex:   # keys Windows doesn't know: skip it rather than not start
                log.warning("can't use shortcut %s = %r: %s", key, hk, ex)
                if key == "menu_hotkey" and hk != DEFAULTS["menu_hotkey"]:
                    # Use Ctrl+Alt+C for now, but only in this session: your own choice stays saved
                    # (it used to be overwritten by the next settings save), and Echo keeps trying it.
                    self._hotkeys.append(keyboard.add_hotkey(DEFAULTS["menu_hotkey"], fn))
                    self._menu_hk_active = DEFAULTS["menu_hotkey"]
                    self._hk_retry = self.root.after(30000, self.register_hotkeys)
                    if not getattr(self, "_hk_warned", False):
                        self._hk_warned = True
                        hk_now = self.pretty_hotkey()
                        self.post(lambda: self.toasts.show(
                            "Your menu shortcut didn't work", f"Using {hk_now} for now. Pick new keys in Settings.",
                            icon=ICON_ERROR, icon_color=AMBER, ms=8000))
        if self._menu_hk_active is None and getattr(self, "_hk_warned", False):
            self._hk_warned = False
            log.info("menu shortcut %s works again", self.cfg.get("menu_hotkey"))
        log.info("shortcuts: menu %s%s, screenshot %s, quick clip %s", self.cfg.get("menu_hotkey"),
                 f" (using {self._menu_hk_active} for now)" if self._menu_hk_active else "",
                 self.cfg.get("screenshot_hotkey") or "off", self.cfg.get("quick_clip_hotkey") or "off")

    def _spawn(self, then, grab=True):
        if getattr(self, "hotkeys_paused", False):  # Settings is recording a new shortcut
            return
        if getattr(self, "_quitting", False):       # closing: start nothing new
            return
        # keep the keyboard hook thread snappy: do the real work elsewhere
        threading.Thread(target=lambda: then(Press(grab)), daemon=True).start()

    def _hotkey_menu(self):
        self._spawn(lambda p: self.post(self.toggle_menu, p))

    # -- actions -----------------------------------------------------------------
    def toggle_menu(self, press):
        if self.overlay:
            self.overlay.close()
            return
        self.overlay = Overlay(self, press)

    def _out_path(self, press, ext, suffix=""):
        folder = videos_folder(self.cfg)       # videos and screenshots share one folder
        if self.cfg.get("per_game_folders", True):
            try:
                folder = game_folder(folder, press.app_name)
            except OSError:      # the drive dropped out just now: _save_safely moves it to this PC
                folder = folder / (clean_name(press.app_name) or "Desktop")
        # names go down to the second: a second save in the same second gets " (2)", so it never
        # overwrites the first (also between saves still being written)
        base = f"{press.app_name} {stamp(press.t)}"
        with _name_lock:
            n, out = 1, folder / f"{base}{suffix}.{ext}"
            while out in _names_taken or out.exists():
                n += 1
                out = folder / f"{base} ({n}){suffix}.{ext}"
            _names_taken.add(out)
            if len(_names_taken) > 500:
                _names_taken.clear()
                _names_taken.add(out)
        return out

    def _reveal(self, path):
        return lambda: subprocess.Popen(["explorer", "/select,", str(path)])

    def pretty_hotkey(self):
        keys = getattr(self, "_menu_hk_active", None) or self.cfg["menu_hotkey"]
        return "+".join(p.capitalize() if len(p) > 1 else p.upper() for p in keys.split("+"))

    def _thumb_of(self, video):
        """A small picture of a saved video's last moment, for its notification."""
        try:
            r = subprocess.run([self.ffmpeg, "-v", "error", "-sseof", "-0.5", "-i", str(video),
                                "-frames:v", "1", "-vf", "scale=480:-2", "-f", "image2pipe",
                                "-c:v", "png", "-"], capture_output=True, timeout=30,
                               creationflags=NO_WINDOW)
            return Image.open(io.BytesIO(r.stdout)).convert("RGB") if r.stdout else None
        except Exception:
            return None

    def _on_this_pc(self, out):
        """Where `out` goes if the chosen save drive can't be reached: Echo's default
        folder on this PC (Videos/Echo), same game folder and name."""
        base = (known_folder("18989B1D-99B5-455B-841C-AB7C74E4DDFC") or (Path.home() / "Videos")) / "Echo"
        folder = base / out.parent.name if self.cfg.get("per_game_folders", True) else base
        folder.mkdir(parents=True, exist_ok=True)
        return folder / out.name

    def _not_where_chosen(self, out):
        """True when `out` isn't in the folder chosen in Settings (that drive wasn't there,
        so Echo already picked its folder on this PC)."""
        raw = reg_get("VideosFolder") or self.cfg.get("save_folder", "")
        if not raw:
            return False
        chosen = os.path.normcase(os.path.abspath(os.path.expandvars(raw)))
        return not os.path.normcase(os.path.abspath(out)).startswith(chosen)

    def _save_safely(self, out, write):
        """Run write(path). If the save drive dropped out (an external drive disconnecting),
        save the same thing on this PC instead, so the moment is never lost.
        Returns (result, path, saved_on_this_pc)."""
        try:
            return write(out), out, self._not_where_chosen(out)
        except Exception:
            alt = self._on_this_pc(out)
            if alt.parent == out.parent:
                raise
            log.exception("couldn't write to %s; saving on this PC instead", out.parent)
            try:
                out.unlink(missing_ok=True)       # a half-written file, if the drive is back
            except OSError:
                pass
            return write(alt), alt, True

    def _error(self, title, e):
        log.exception(title)
        why = str(e)
        if getattr(e, "errno", None) == 28 or getattr(e, "winerror", None) == 112 or "No space left" in why:
            why = "The drive is full. Free up some space, then try again."
        elif re.search(r"@ [0-9a-fA-F]{8,}\]|ffmpeg failed|Invalid data|Error opening|Conversion failed", why):
            # ffmpeg's own wording means nothing to people (the details are in the log)
            why = "Something went wrong while writing the file. Try again in a moment."
        self.post(lambda: self.toasts.show(title, why[:160], icon=ICON_ERROR, icon_color=RED, ms=8000))

    def _saved_one(self):
        self._saving = max(0, self._saving - 1)
        self._apply_pending_settings()

    def save_screenshot(self, press):
        self._saving += 1
        rec, capturing = self.recorder, self.capturing

        def work():
            try:
                out = self._out_path(press, "png")   # off the UI thread: the drive may be asleep
                img = press.take_shot()
                # shrink before converting, so the check never copies the full-size image
                black = img is None or max(hi for _, hi in img.resize((64, 36)).convert("RGB").getextrema()) < 10
                if black and capturing and rec.segments():
                    # exclusive-fullscreen games can come out black: use the video buffer instead
                    grab, img = img, None

                    def write(path):
                        try:
                            write_whole(path, lambda tmp: rec.frame_at(press.t, tmp))
                        except Exception as ex:
                            if grab is None:
                                raise
                            log.warning("buffer frame failed (%s); saving the screen as it was grabbed",
                                        str(ex).strip()[-200:])
                            # the screen really was black (asleep)
                            write_whole(path, lambda tmp: grab.save(tmp, format="PNG", compress_level=1))
                            return press.thumb
                        with Image.open(path) as im:
                            return im.resize((480, max(1, round(480 * im.height / im.width))), Image.BILINEAR)
                elif img is None:
                    raise RuntimeError("The screen couldn't be read.")
                else:
                    def write(path):
                        write_whole(path, lambda tmp: img.save(tmp, format="PNG", compress_level=1))
                        return press.thumb
                thumb, saved, here = self._save_safely(out, write)
                img = None
                self.gallery.prime(saved, thumb)
                self.post(self.trim_memory)
                self.post(lambda: self.toasts.show("Screenshot saved",
                                                   "Save drive not found · saved on this PC" if here else "",
                                                   icon=ICON_CAMERA, on_click=self._reveal(saved)))
            except Exception as e:
                self._error("Couldn't save screenshot", e)
            finally:
                self.post(self._saved_one)

        threading.Thread(target=work, daemon=True).start()

    def save_clip(self, press, sec):
        if not self.capturing:
            return self.nothing_to_save()
        toast = self.toasts.show("Saving video clip…", f"Last {say_length(sec)}",
                                 icon=ICON_VIDEO, busy=True, ms=0)
        self._saving += 1
        rec = self.recorder     # the buffer as it is now (a settings change can't swap it mid-save)

        def work():
            try:
                out = self._out_path(press, "mp4")   # off the UI thread: the drive may be asleep
                dur, saved, here = self._save_safely(
                    out, lambda path: rec.export(press.t - sec, press.t, path))
                sub = clock(dur)
                if dur < sec - rec.SEG:
                    sub += "  ·  all that was recorded so far"
                if here:
                    sub += "  ·  save drive not found, saved on this PC"
                thumb = press.thumb or self._thumb_of(saved)
                self.gallery.prime(saved, thumb, dur)
                self.post(lambda: toast.set("Video clip saved", sub, icon=ICON_VIDEO,
                                            on_click=self._reveal(saved)))
            except Exception as e:
                self.post(toast.dismiss)
                self._error("Couldn't save video clip", e)
            finally:
                self.post(self._saved_one)

        threading.Thread(target=work, daemon=True).start()

    def toggle_recording(self, press=None):
        rec = self.recorder
        hide_menu = SHOW_IN_SHARES and press is not None    # the menu may be in the video: cut it out
        if rec.rec_start is None:
            if not self.capturing:     # waiting for a game: start capturing for this recording
                if self._stopping:
                    return self.toasts.show("One moment", "Echo is still pausing. Try again in a second.",
                                            icon=ICON_RECORD, ms=2500)
                self.start_recorder()
                rec = self.recorder
            rec.rec_start = time.time() + (0.6 if hide_menu else 0)
            self.toasts.set_recording(rec.rec_start)
            self.toasts.show("Recording", f"{self.pretty_hotkey()} › Stop recording to finish",
                             icon=ICON_RECORD, icon_color=RED, ms=4000)
            return
        start, end = rec.rec_start, (press.t if hide_menu else time.time())
        rec._protect_from(start)  # keep segments until the export has finished
        rec.rec_start = None
        self.toasts.set_recording(None)
        p = Press(grab=False)
        p.t = start
        toast = self.toasts.show("Saving recording…", clock(end - start),
                                 icon=ICON_VIDEO, busy=True, ms=0)

        def work():
            try:
                out = self._out_path(p, "mp4", " (recording)")   # off the UI thread
                dur, saved, here = self._save_safely(out, lambda path: rec.export(start, end, path))
                thumb = self._thumb_of(saved)
                self.gallery.prime(saved, thumb, dur)
                sub = clock(dur) + ("  ·  save drive not found, saved on this PC" if here else "")
                self.post(lambda: toast.set("Recording saved", sub, icon=ICON_VIDEO,
                                            on_click=self._reveal(saved)))
            except Exception as e:
                self.post(toast.dismiss)
                self._error("Couldn't save recording", e)
            finally:
                rec._unprotect(start)
                self.post(self._apply_pending_settings)

        threading.Thread(target=work, daemon=True).start()

    def _apply_pending_settings(self):
        """Video settings changed during a recording: put them into effect now it's saved."""
        if (self.pending_cfg and self.recorder.rec_start is None and not self.recorder._protect
                and not self._saving and not getattr(self, "_quitting", False)):
            log.info("applying settings changed during the recording: %s", sorted(self.pending_cfg))
            self.pending_cfg = {}
            self.reload()

    # -- tray ------------------------------------------------------------------------
    def start_tray(self):
        import pystray

        app = self

        class EchoTrayIcon(pystray.Icon):
            """Left-click opens the Echo menu; right-click opens Echo's own dark menu
            (instead of the plain white Windows one)."""

            def _on_notify(self, wparam, lparam):
                if os.environ.get("ECHO_TRAY_DEBUG"):
                    log.info("tray notify wparam=%s lparam=0x%x", wparam, lparam)
                if lparam == 0x0202:    # WM_LBUTTONUP
                    app.post(app.tray_open_menu)
                elif lparam == 0x0205:  # WM_RBUTTONUP
                    app.post(app.tray_show_menu)

        self.tray_menu = None
        self.tray = EchoTrayIcon(APP, echo_icon(64), APP_TITLE)
        threading.Thread(target=self.tray.run, daemon=True, name="tray").start()

    def tray_show_menu(self):
        if self.tray_menu:
            self.tray_menu.close()
            return
        self.tray_menu = TrayMenu(self)

    def tray_open_menu(self):
        if not self.overlay:
            self.overlay = Overlay(self, Press())
        self._hold_focus()

    def tray_check_updates(self):
        """Look for a newer Echo now and say what was found, in a notice at the top right."""
        if self._updating or getattr(self, "_checking", False):
            return
        if self.update_info:
            return self.open_update_card()
        self._checking = True
        t = self.toasts.show("Checking for updates…", f"You have Echo {APP_VERSION}",
                             icon=ICON_UPDATE, ms=0)

        def work():
            try:
                info = fetch_update_info()
            except Exception as e:
                log.info("update check (from the tray) failed: %s", e)
                self.post(lambda: done(None, failed=True))
                return
            self.post(lambda: done(info))

        def done(info, failed=False):
            self._checking = False
            if failed:
                t.set("Couldn't check for updates", "Check your internet connection and try again.",
                      icon=ICON_ERROR, icon_color=RED, ms=5000)
            elif info and version_tuple(info["version"]) > version_tuple(APP_VERSION):
                log.info("update available: %s", info["version"])
                t.dismiss()
                self.update_info = info
                self.open_update_card()      # you asked: show what's new straight away
            else:
                t.set("Echo is up to date", f"You have the newest version ({APP_VERSION}).",
                      icon="", ms=4000)
        threading.Thread(target=work, daemon=True, name="update-check-now").start()

    def tray_whats_new(self):
        """Show what changed in the version you have, as a page in the middle of Settings (read
        from its release page once, then kept)."""
        self.tray_open_settings()
        ov = self.overlay
        if not ov or ov.mode != "settings" or ov.closing:
            return
        try:     # kept from last time: no waiting, no internet needed
            cached = json.loads(NEWS_CACHE.read_text(encoding="utf-8"))
            if cached.get("version") == APP_VERSION and cached.get("changes") and isinstance(cached["changes"], list):
                return ov.show_news([str(c) for c in cached["changes"]])
        except (OSError, ValueError, AttributeError):
            pass
        ov.show_news(None)
        if getattr(self, "_news_busy", False):
            return
        self._news_busy = True

        def work():
            try:
                changes = fetch_whats_new()
            except Exception as e:
                log.info("couldn't read what's new: %s", e)
                changes = None
            self.post(lambda: done(changes))

        def done(changes):
            self._news_busy = False
            o = self.overlay
            if o and o.mode == "settings" and not o.closing and getattr(o, "_news", None) is not None:
                o.show_news(changes or "error")

        threading.Thread(target=work, daemon=True, name="whats-new").start()

    def report_bug(self):
        o = self.overlay
        if o and not o.closing:
            o.open_link(BUG_URL)    # closes the menu so the browser comes to the front
            return
        try:
            os.startfile(BUG_URL)
        except OSError:
            log.exception("couldn't open %s", BUG_URL)

    def save_report(self):
        """Settings > System > Save a report: one text file on the desktop, shown in its folder."""
        if getattr(self, "_reporting", False):
            return
        self._reporting = True
        if self.overlay and not self.overlay.closing:
            self.overlay.close(restore_focus=False)
        toast = self.toasts.show("Making your report…", "This can take a moment", icon=ICON_NEWS, busy=True, ms=0)
        rec = self.recorder
        state = (f"capturing: {self.capturing}, recorder: {rec.status}, encoder: {rec.encoder}, "
                 f"buffered: {rec.buffered_seconds():.0f} s")

        def work():
            try:
                import echo_report
                folder = videos_folder(self.cfg)
                desk = known_folder("B4BFCC3A-DB2C-424C-B029-7FE99A87C641") or Path.home()
                scan = self.gallery._scan      # (when, [(mtime, path), ...]) newest first
                clips = [p for _, p in (scan[1] if scan else []) if p.suffix.lower() in media.VIDEO_EXT][:4]
                out = echo_report.make(desk / time.strftime("Echo report %Y-%m-%d %H-%M-%S.txt"), APP_VERSION,
                                       self.cfg, DATA, self.ffmpeg, screen_sizes(), folder, clips, state)
                self.post(lambda: toast.set("Report saved on your desktop", "Send that file to whoever is helping you",
                                            icon=ICON_NEWS, on_click=self._reveal(out)))
                self._reveal(out)()
            except Exception as e:
                self.post(toast.dismiss)
                self._error("Couldn't make the report", e)
            finally:
                self._reporting = False

        threading.Thread(target=work, daemon=True, name="report").start()

    def tray_support(self):
        try:
            os.startfile(SUPPORT_URL)
        except OSError:
            log.exception("couldn't open %s", SUPPORT_URL)

    def tray_open_folder(self):
        os.startfile(videos_folder(self.cfg))

    def tray_open_settings(self):
        if not self.overlay:
            self.overlay = Overlay(self, Press(grab=False))
        if self.overlay.mode in ("viewer", "trim", "confirm", "trimsave"):
            self.overlay.leave_viewer()   # the preview closes (it kept playing behind Settings)
        if self.overlay.mode != "settings":
            self.overlay.enter_settings()
        self._hold_focus()

    def _hold_focus(self):
        """Opened from the tray: make sure the Echo menu really has the keyboard, a moment after
        Windows has finished moving focus around."""
        for ms in (80, 250):
            self.root.after(ms, lambda: self.overlay and not self.overlay.closing and self.overlay._refocus())

    def set_autostart(self, on):
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
        with key:
            if on:
                if FROZEN:
                    cmd = f'"{sys.executable}"'
                else:
                    pyw = Path(sys.executable).with_name("pythonw.exe")
                    cmd = f'"{pyw}" "{Path(__file__).resolve()}"'
                winreg.SetValueEx(key, APP, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, APP)
                except FileNotFoundError:
                    pass

    def reload(self):
        self.cfg = load_config()
        set_theme(self.cfg.get("menu_style", "classic"))
        if self.recorder.rec_start:
            self.toasts.show("Stop your recording first", "Settings can't change mid-recording.",
                             icon=ICON_ERROR, icon_color=RED, ms=4000)
            return
        self.recorder.stop()
        if self.capturing or self.cfg.get("capture_mode") != "games":
            self.start_recorder()
        else:
            self._idle_recorder()
        self.register_hotkeys()

    def _busy_saving(self):
        return bool(self._saving or self.recorder._protect)

    def quit(self):
        """Quit Echo, but never in the middle of saving: a recording still running is stopped and
        saved first, and clips still being written are finished (closing used to lose them)."""
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        if self.recorder.rec_start:
            self.toggle_recording()
        self._quit_when_saved(time.monotonic())

    def _quit_when_saved(self, since, told=False):
        if self._busy_saving() and time.monotonic() - since < 180:
            if not told:
                self.toasts.show("Finishing your save…", "Echo closes as soon as it's done",
                                 icon=ICON_VIDEO, busy=True, ms=0)
            self.root.after(200, lambda: self._quit_when_saved(since, True))
            return
        self._quit_now()

    def _quit_now(self):
        self.recorder.stop()
        try:
            self.tray.stop()
        except Exception:
            pass
        shutil.rmtree(BUFFER_ROOT, ignore_errors=True)
        self.root.quit()

    def run(self):
        self._listen_for_second_launch()
        self.root.mainloop()

    # -- updates -------------------------------------------------------------
    def _start_update_checks(self):
        """Look for a newer Echo shortly after start (once the "Echo is capturing" notice is up),
        then once a day. Nothing about you is sent: Echo only reads the latest version number."""
        if not UPDATE_FEED:
            return

        def loop():
            self._started.wait(45)
            time.sleep(1)
            clean_old_updates()
            while True:
                if self.cfg.get("check_updates", True) and not self._updating:
                    try:
                        info = fetch_update_info()
                        if info and version_tuple(info["version"]) > version_tuple(APP_VERSION):
                            log.info("update available: %s", info["version"])
                            self.post(self._update_found, info)
                    except Exception as e:
                        log.info("update check failed: %s", e)
                time.sleep(24 * 3600)
        threading.Thread(target=loop, daemon=True, name="update-check").start()

    def _update_found(self, info):
        if self._updating:
            return
        if any(isinstance(t, UpdateCard) and not t.closing and not t.as_toast for t in self.toasts.items):
            self.update_info = info
            return
        self.update_info = info
        if self._hello and not self._hello.closing:  # show it right after "Echo is capturing" goes
            self.root.after(500, lambda: self._update_found(info))
            return
        # short on purpose: the changes are in the card it opens
        self.toasts.show(f"Echo {info['version']} is available", "Click to see what's new",
                         icon=ICON_UPDATE, ms=7000, on_click=self.open_update_card)

    def open_update_card(self):
        if self.update_info and not self._updating:
            self.toasts.show_update(self.update_info)

    def install_update(self, card=None):
        info = self.update_info
        if not info or self._updating:
            return card.dismiss() if card else None
        if self.recorder.rec_start:
            if card:
                return card.shrink_to_toast("Stop your recording first", "Then update from the tray menu.",
                                            icon=ICON_ERROR, icon_color=RED, ms=5000)
            self.toasts.show("Stop your recording first", "Then update from the tray menu.",
                             icon=ICON_ERROR, icon_color=RED, ms=5000)
            return
        self._updating = True
        title = f"Updating Echo to {info['version']}"
        first = dict(icon=ICON_UPDATE, busy=True, ms=0, progress=0.0)
        # the notice on screen: if it's clicked away, set() brings back one fresh notice, kept here
        box = [card.shrink_to_toast(title, "Downloading...", **first) if card and not card.closing
               else self.toasts.show(title, "Downloading...", **first)]
        log.info("downloading update %s from %s", info["version"], info["url"])

        def progress(got, total, last=[0.0]):
            now = time.monotonic()
            if now - last[0] >= 0.25 or got == total:
                last[0] = now
                sub = (f"Downloading... {got * 100 // total}%  ({got / 1e6:.0f} of {total / 1e6:.0f} MB)"
                       if total else f"Downloading... {got / 1e6:.0f} MB")
                frac = got / total if total else None
                self.post(lambda: box.__setitem__(0, box[0].set(title, sub, icon=ICON_UPDATE, busy=True,
                                                                ms=0, progress=frac)))

        def work():
            try:
                path = download_update(info, progress)
            except Exception as e:
                log.exception("update download failed")
                self.post(lambda err=e: self._update_failed(box[0], err))
                return
            self.post(lambda: self._install_downloaded(box[0], title, path))
        threading.Thread(target=work, daemon=True, name="update-download").start()

    def _update_failed(self, t, e):
        self._updating = False
        why = str(e) if isinstance(e, IOError) and not hasattr(e, "reason") and str(e).endswith(".") else \
            "Check your internet connection."
        t.set("Couldn't update Echo", f"{why} Try again from the tray menu.", icon=ICON_ERROR, icon_color=RED,
              ms=8000)

    def _install_downloaded(self, t, title, path):
        if self.recorder.rec_start:  # a recording started during the download: don't cut it off
            self._updating = False
            t.set("Update downloaded", "Stop your recording, then update from the tray menu.",
                  icon=ICON_UPDATE, ms=6000)
            return
        if self._busy_saving():   # a clip is still being written: let it finish first
            t = t.set(title, "Finishing your save first…", icon=ICON_UPDATE, busy=True, ms=0, progress=1.0)
            self.root.after(300, lambda: self._install_downloaded(t, title, path))
            return
        t = t.set(title, "Installing. Echo will be back in a few seconds.", icon=ICON_UPDATE, busy=True, ms=0,
                  progress=1.0)
        self.root.after(1200, lambda: self._run_installer(t, path))

    def _run_installer(self, t, path):
        """Close Echo, then let the installer replace it (silently) and start the new Echo."""
        log.info("installing update from %s", path)
        ov = self.overlay
        if ov is not None and not ov.closing and ov.mode == "settings":
            try:      # Settings is open (Update can be started from there): keep what you changed
                if any(ov.scfg.get(k) != self.cfg.get(k) for k in DEFAULTS):
                    save_config(ov.scfg)
            except Exception:
                log.exception("couldn't save Settings before updating")
        self.recorder.stop()
        try:
            self.tray.stop()
        except Exception:
            pass
        shutil.rmtree(BUFFER_ROOT, ignore_errors=True)
        # Started through "cmd /c start" so the installer isn't Echo's child: the installer closes
        # Echo.exe together with everything it started, which would otherwise include itself.
        cmd = (f'start "" "{path}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /UPDATED=1 '
               f'"/LOG={UPDATE_DIR / "install-log.txt"}"')
        try:
            # one plain command line: cmd doesn't understand the \" quoting Python uses for lists
            subprocess.Popen(f'cmd.exe /d /c {cmd}', creationflags=NO_WINDOW, close_fds=True, cwd=str(UPDATE_DIR))
        except Exception as e:
            log.exception("could not start the installer")
            self._updating = False
            self.start_recorder()
            self.start_tray()
            t.set("Couldn't update Echo", str(e), icon=ICON_ERROR, icon_color=RED, ms=8000)
            return
        logging.shutdown()
        os._exit(0)

    def _listen_for_second_launch(self):
        """When Echo is opened again (desktop icon, Start menu) while it already runs, the new
        copy just signals us and quits; we answer with Echo's own notice in the corner."""
        ev = kernel32.CreateEventW(None, False, False, ALREADY_RUNNING_EVENT)
        if not ev:
            return

        def wait():
            while kernel32.WaitForSingleObject(ev, 0xFFFFFFFF) == 0:
                self.post(self._show_already_running)
        threading.Thread(target=wait, daemon=True, name="opened-again").start()

    def _show_already_running(self):
        self.toasts.show("Echo is already running", f"Press {self.pretty_hotkey()} to open the menu",
                         icon="echo", ms=4500)


def autostart_on():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            winreg.QueryValueEx(k, APP)
            return True
    except OSError:
        return False


def main():
    set_dpi_aware()
    mutex = kernel32.CreateMutexW(None, False, "Local\\EchoSingleInstance")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        # Echo is already running: ask it to show its own notice in the corner, then quit
        ev = kernel32.OpenEventW(0x0002, False, ALREADY_RUNNING_EVENT)  # EVENT_MODIFY_STATE
        if ev:
            kernel32.SetEvent(ev)
            kernel32.CloseHandle(ev)
            return
        root = tk.Tk()    # an older Echo that can't show the notice: fall back to a message box
        root.withdraw()
        messagebox.showinfo(APP_TITLE, "Echo is already running (look for it in the system tray).")
        return
    try:
        App().run()
    except Exception:
        log.exception("fatal error")
        raise
    finally:
        del mutex


if __name__ == "__main__":
    main()
