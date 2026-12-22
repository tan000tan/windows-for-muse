"""本地截屏点击服务 v2.12.0 (P2f)。严格仅绑 127.0.0.1:8765，不对公网开放。

v2.12.0 (P2f) 变更：
- 新增纯只读 GET /diag/route：无参数，校验本地回环绑定、transfer 规范目录、可执行后缀防护、
  ToDesk_Service 只读状态、tailscale serve status 与 TUN 适配器只读探测（外部命令强制参数数组 shell=False、
  超时 <=1500ms 强杀置 unknown 仍返 200 核心字段、0 次重试，禁止泄露公网 IP/私钥/TOKEN/隐私目录），
  读取只读静态配置 config/app_profiles.json（缺失或损坏置 version="invalid" 并在 hints 告警）；严禁任何写路由接口。
- 新增只读版本化配置 config/app_profiles.json（覆盖 wechat/epic/solidworks/office/browser/netcourse/qq/douyin 8 类应用）。
- 保留 P0a–P2e 全部安全约束与冻结接口向后兼容；无新重依赖、无 Git 操作；P2 全期收官。

坐标约定：所有输入坐标使用 0-1000 归一化坐标（左上 0,0，右下 1000,1000），
矩形统一使用双字段 rect_norm（0-1000）与 rect_px（物理像素），不使用含糊的 rect。
"""
import atexit
import base64
import hashlib
import hmac
import importlib.util
import io
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    # 必须在导入 pyautogui 之前设置 DPI 感知，确保所有窗口坐标与截图像素一致
    try:
        _user32_dpi = ctypes.WinDLL("user32", use_last_error=True)
        _user32_dpi.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        _user32_dpi.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if not _user32_dpi.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            raise OSError("SetProcessDpiAwarenessContext failed")
    except Exception:
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.WinDLL("user32").SetProcessDPIAware()
            except Exception:
                pass

import pyautogui
from flask import Flask, jsonify, make_response, request, send_file
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageGrab

from clipboard_sta import (
    CF_DIB,
    CF_HDROP,
    CF_HTML,
    CF_PNG,
    CF_UNICODETEXT,
    CLIPBOARD_MAX_RESTORE_MS,
    CLIPBOARD_MAX_TEXT_LEN,
    FMT_HTML_MAX_BYTES,
    FMT_TEXT_MAX_BYTES,
    SNAPSHOT_TTL_DEFAULT_MS,
    SNAPSHOT_TTL_MAX_MS,
    SNAPSHOT_TTL_MIN_MS,
    ClipboardManager,
    build_cf_hdrop,
    build_cf_html,
    decode_png_and_build_dib,
)
from security_p1a import FORBIDDEN_EXTENSIONS, ConfirmStore, TransferFileManager
from som_marks import (
    SHOT_TTL_S,
    ShotMarkStore,
    compare_region_signatures,
    compute_region_signature,
    render_som_image,
)

VERSION = "2.13.0"
PHASE = "P2f"
BOUND_HOST = "127.0.0.1"
BOUND_PORT = 8765
MAX_SHOT_WIDTH = 1280
MAX_SHOT_LONG_EDGE = 1600
MAX_CROP_SIDE = 1600
DEFAULT_CROP_W = 200.0
DEFAULT_CROP_H = 200.0
DEFAULT_CROP_SCALE = 2.0
MIN_CROP_SCALE = 0.5
MAX_CROP_SCALE = 4.0
MAX_TYPE_LEN = 500
MAX_TITLE_QUERY_LEN = 200
RATE_LIMIT_WINDOW_S = 60.0
RATE_LIMIT_PER_MIN = 120  # 常规操作接口单 IP 每分钟请求上限
RATE_LIMIT_HEAVY_PER_MIN = 30  # 重负载/高风险接口单 IP 每分钟请求上限
RATE_LIMIT_EXEMPT_PATHS = frozenset({"/health"})
RATE_LIMIT_HEAVY_PATHS = frozenset({"/file", "/batch", "/elements"})
MEMORY_LIMIT_MB = 300
ACTIVATE_TIMEOUT_S = 2.0
ACTIVATE_POLL_INTERVAL_S = 0.05
IME_QUERY_TIMEOUT_MS = 50

# P0b UIA / verify 常量
UIA_DEFAULT_MAX_DEPTH = 4
UIA_MAX_DEPTH = 6
UIA_DEFAULT_LIMIT = 100
UIA_MAX_LIMIT = 200
UIA_DEFAULT_TIMEOUT_S = 2.5
UIA_MIN_TIMEOUT_S = 0.2
UIA_MAX_TIMEOUT_S = 5.0
UIA_WORKER_STARTUP_TIMEOUT_S = 6.0
# P2c UIA 预热探针 / element_ref / invoke / set_value 常量
UIA_SNAPSHOT_TTL_MS = 30000
UIA_SNAPSHOT_MAX = 32
UIA_PROBE_MIN_TIMEOUT_MS = 500
UIA_PROBE_MAX_TIMEOUT_MS = 2000
UIA_PROBE_DEFAULT_TIMEOUT_MS = 1000
UIA_ACTION_MIN_TIMEOUT_MS = 500
UIA_ACTION_MAX_TIMEOUT_MS = 3000
UIA_ACTION_DEFAULT_TIMEOUT_MS = 1500
UIA_SET_VALUE_MAX_LEN = 10000
UIA_VERIFY_MIN_THRESHOLD = 0.001
UIA_VERIFY_MAX_THRESHOLD = 0.5
UIA_WORKER_HUNG_GRACE_S = 0.5
UIA_ACTION_HARD_GRACE_S = 0.35
UIA_STATE_COMPARE_KEYS = ("name", "enabled", "checked", "value", "selected", "toggle_state", "is_expanded")
DIFF_DEFAULT_THRESHOLD = 0.005
DIFF_DEFAULT_PAD_PX = 80
DIFF_MAX_SIDE = 640
DIFF_PIXEL_DELTA = 10
DIFF_MAX_IGNORE_REGIONS = 20
VERIFY_DEFAULT_WAIT_MS = 250
VERIFY_MAX_WAIT_MS = 2000

# P2d batch 收口常量（幂等重放 + 冲突隔离 + 模态拦截 + 虚拟列表失活）
BATCH_MAX_STEPS = 20
BATCH_STEP_TIMEOUT_MIN_MS = 500
BATCH_STEP_TIMEOUT_MAX_MS = 5000
BATCH_STEP_TIMEOUT_DEFAULT_MS = 2000
BATCH_STEP_TIMEOUT_DEFAULT_S = 2.0
BATCH_STEP_TIMEOUT_MAX_S = 5.0
BATCH_TOTAL_TIMEOUT_DEFAULT_S = 20.0
BATCH_TOTAL_TIMEOUT_MAX_S = 30.0
BATCH_DEDUP_TTL_S = 300.0  # 300s LRU
BATCH_DEDUP_MAX = 256
ANCHOR_DEFAULT_MAX_DRIFT = 0.02
BATCH_DANGEROUS_ACTIONS = frozenset({
    "file", "file_read", "file_write", "file_overwrite", "file_delete",
    "cf_hdrop", "clipboard_formats", "clipboard", "paste", "drag",
    "confirm", "shutdown", "reboot", "logout", "format", "shell", "exec", "eval",
    "delete", "system", "registry",
})
BATCH_NAV_KEYS = frozenset({"pageup", "pagedown", "home", "end"})
BATCH_WAIT_CONDITIONS = frozenset({
    "window_appears", "window_disappears", "element_appears", "screen_stable",
})
_P2D_STATS = {
    "modal_intercepted": 0,
    "request_id_conflict": 0,
    "idempotent_replay": 0,
    "scroll_invalidations": 0,
}

# P2e 三原语常量
DRAG_RESTRICTED_CLASSES = frozenset({"CabinetWClass", "Progman", "WorkerW"})
DRAG_STEPS_MIN, DRAG_STEPS_MAX, DRAG_STEPS_DEFAULT = 6, 20, 10
DRAG_HOLD_MIN_MS, DRAG_HOLD_MAX_MS, DRAG_HOLD_DEFAULT_MS = 50, 500, 100
CTX_DETECT_MIN_MS, CTX_DETECT_MAX_MS, CTX_DETECT_DEFAULT_MS = 100, 1500, 500
CTX_LOCAL_DIFF_THRESHOLD = 0.015
CTX_MENU_CLASSES = frozenset({
    "#32768",
    "Xaml_WindowedPopupClass",
    "Microsoft.UI.Content.PopupWindowSiteBridge",
    "MenuSite",
})
HOVER_HOLD_MIN_MS, HOVER_HOLD_MAX_MS, HOVER_HOLD_DEFAULT_MS = 100, 2000, 400
_P2E_STATS = {
    "drag_count": 0,
    "drag_restricted_blocked": 0,
    "drag_confirm_blocked": 0,
    "drag_interrupted_count": 0,
    "drag_stuck_key_count": 0,
    "context_menu_count": 0,
    "context_menu_win32_count": 0,
    "context_menu_diff_count": 0,
    "hover_count": 0,
    "release_hook_calls": 0,
}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UIA_WORKER_SCRIPT = os.path.join(BASE_DIR, "uia_worker.py")
TRANSFER_DIR = os.path.join(BASE_DIR, "transfer")
TODESK_PROBE_PATH = os.path.join(BASE_DIR, "todesk_probe.json")
APP_PROFILES_PATH = os.path.join(BASE_DIR, "config", "app_profiles.json")
DIAG_SUBPROCESS_TIMEOUT_S = 1.5
REQUIRED_APP_PROFILES = ("wechat", "epic", "solidworks", "office", "browser", "netcourse", "qq", "douyin")
REQUIRED_FORBIDDEN_EXTS = frozenset({
    ".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".wsf",
    ".msi", ".com", ".scr", ".pif", ".hta", ".dll", ".sys", ".reg",
    ".lnk", ".cpl", ".msc",
})
REQUIRED_PROFILE_REDLINES = (
    "zero_process_injection",
    "zero_target_memory_rw",
    "zero_privilege_escalation",
)
RUNTIME_STATE_FILE = os.path.join(BASE_DIR, "runtime_state.json")
START_MONOTONIC = time.monotonic()


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_runtime_state_atomic(state_path: str, payload: dict) -> None:
    parent = os.path.dirname(os.path.abspath(state_path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{state_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, state_path)


def init_runtime_state(state_path: str = RUNTIME_STATE_FILE) -> dict:
    """启动时读取轻量状态文件判断上次是否异常退出，并写入本次运行态（严禁含任何敏感数据）。"""
    unclean_restart = False
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                prev = json.load(f)
            if not isinstance(prev, dict) or prev.get("clean_shutdown") is not True:
                unclean_restart = True
        except Exception:
            unclean_restart = True

    boot_id = uuid.uuid4().hex
    started_at = _utc_now_iso()
    state_payload = {
        "boot_id": boot_id,
        "started_at": started_at,
        "pid": os.getpid(),
        "clean_shutdown": False,
        "ended_at": None,
    }
    try:
        _write_runtime_state_atomic(state_path, state_payload)
    except Exception:
        pass
    return {
        "boot_id": boot_id,
        "started_at": started_at,
        "unclean_restart": unclean_restart,
        "ephemeral_state_reset": True,
        "state_path": state_path,
    }


def mark_clean_shutdown(state_path: str = RUNTIME_STATE_FILE, boot_id: str = None) -> None:
    """正常退出时将 runtime_state.json 标记为 clean_shutdown=true。"""
    try:
        if not os.path.exists(state_path):
            return
        with open(state_path, "r", encoding="utf-8") as f:
            cur = json.load(f)
        if not isinstance(cur, dict):
            return
        if boot_id and cur.get("boot_id") != boot_id:
            return
        cur["clean_shutdown"] = True
        cur["ended_at"] = _utc_now_iso()
        _write_runtime_state_atomic(state_path, cur)
    except Exception:
        pass


_RUNTIME_STATE = init_runtime_state()
atexit.register(mark_clean_shutdown, RUNTIME_STATE_FILE, _RUNTIME_STATE["boot_id"])

if sys.platform == "win32":
    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004
    _INPUT_KEYBOARD = 1
    _DWMWA_EXTENDED_FRAME_BOUNDS = 9
    _DWMWA_CLOAKED = 14
    _SW_SHOW = 5
    _SW_RESTORE = 9
    _WM_NULL = 0x0000
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SC_MANAGER_CONNECT = 0x0001
    _SERVICE_QUERY_STATUS = 0x0004
    _SC_STATUS_PROCESS_INFO = 0
    _ERROR_SERVICE_DOES_NOT_EXIST = 1060
    _TH32CS_SNAPPROCESS = 0x00000002
    _WM_IME_CONTROL = 0x0283
    _IMC_GETCONVERSIONMODE = 0x0001
    _IMC_GETOPENSTATUS = 0x0005
    _SMTO_ABORTIFHUNG = 0x0002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _CREATE_NO_WINDOW = 0x08000000

    _SERVICE_STATE_MAP = {
        1: "stopped",
        2: "start_pending",
        3: "stop_pending",
        4: "running",
        5: "continue_pending",
        6: "pause_pending",
        7: "paused",
    }

    _LANG_TAG_MAP = {
        0x0804: "zh-CN",
        0x0404: "zh-TW",
        0x0C04: "zh-HK",
        0x1004: "zh-SG",
        0x0409: "en-US",
        0x0809: "en-GB",
        0x0411: "ja-JP",
        0x0412: "ko-KR",
    }

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", _POINT),
            ("ptMaxPosition", _POINT),
            ("rcNormalPosition", _RECT),
        ]

    class _SERVICE_STATUS_PROCESS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", wintypes.DWORD),
            ("dwCurrentState", wintypes.DWORD),
            ("dwControlsAccepted", wintypes.DWORD),
            ("dwWin32ExitCode", wintypes.DWORD),
            ("dwServiceSpecificExitCode", wintypes.DWORD),
            ("dwCheckPoint", wintypes.DWORD),
            ("dwWaitHint", wintypes.DWORD),
            ("dwProcessId", wintypes.DWORD),
            ("dwServiceFlags", wintypes.DWORD),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _imm32 = ctypes.WinDLL("imm32", use_last_error=True)
    try:
        _shcore = ctypes.WinDLL("shcore", use_last_error=True)
    except OSError:
        _shcore = None

    _SM_CMONITORS = 80
    _MONITORINFOF_PRIMARY = 1
    _MDT_EFFECTIVE_DPI = 0

    class _MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    _MonitorEnumProc = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(_RECT), wintypes.LPARAM
    )
    _user32.EnumDisplayMonitors.argtypes = (
        wintypes.HDC, ctypes.POINTER(_RECT), _MonitorEnumProc, wintypes.LPARAM
    )
    _user32.EnumDisplayMonitors.restype = wintypes.BOOL
    _user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(_MONITORINFOEXW))
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.GetThreadDpiAwarenessContext.argtypes = ()
    _user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    _user32.GetAwarenessFromDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
    _user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
    _user32.GetDpiForSystem.argtypes = ()
    _user32.GetDpiForSystem.restype = wintypes.UINT
    if _shcore is not None:
        _shcore.GetDpiForMonitor.argtypes = (
            wintypes.HMONITOR, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)
        )
        _shcore.GetDpiForMonitor.restype = ctypes.c_long

    _user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int)
    _user32.SendInput.restype = wintypes.UINT
    _user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.EnumWindows.argtypes = (_EnumWindowsProc, wintypes.LPARAM)
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = (wintypes.HWND,)
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsWindowEnabled.argtypes = (wintypes.HWND,)
    _user32.IsWindowEnabled.restype = wintypes.BOOL
    _user32.GetLastActivePopup.argtypes = (wintypes.HWND,)
    _user32.GetLastActivePopup.restype = wintypes.HWND
    _user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    _user32.GetClassNameW.restype = ctypes.c_int
    class _GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", _RECT),
        ]

    _user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
    _user32.SetCursorPos.restype = wintypes.BOOL
    _user32.GetGUIThreadInfo.argtypes = (wintypes.DWORD, ctypes.POINTER(_GUITHREADINFO))
    _user32.GetGUIThreadInfo.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = (wintypes.HWND,)
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(_RECT))
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowPlacement.argtypes = (wintypes.HWND, ctypes.POINTER(_WINDOWPLACEMENT))
    _user32.GetWindowPlacement.restype = wintypes.BOOL
    _user32.GetForegroundWindow.argtypes = ()
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = (wintypes.HWND,)
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    _user32.ShowWindowAsync.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
    _user32.AttachThreadInput.restype = wintypes.BOOL
    _user32.GetKeyboardLayout.argtypes = (wintypes.DWORD,)
    _user32.GetKeyboardLayout.restype = ctypes.c_void_p
    _user32.SendMessageTimeoutW.argtypes = (
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    )
    _user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

    _kernel32.GetCurrentThreadId.argtypes = ()
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    _kernel32.GetCurrentProcess.argtypes = ()
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    )
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.K32GetProcessMemoryInfo.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    )
    _kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL

    _dwmapi.DwmGetWindowAttribute.argtypes = (
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    _advapi32.OpenSCManagerW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    _advapi32.OpenSCManagerW.restype = wintypes.HANDLE
    _advapi32.OpenServiceW.argtypes = (wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD)
    _advapi32.OpenServiceW.restype = wintypes.HANDLE
    _advapi32.QueryServiceStatusEx.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    _advapi32.QueryServiceStatusEx.restype = wintypes.BOOL
    _advapi32.CloseServiceHandle.argtypes = (wintypes.HANDLE,)
    _advapi32.CloseServiceHandle.restype = wintypes.BOOL

    _imm32.ImmGetDefaultIMEWnd.argtypes = (wintypes.HWND,)
    _imm32.ImmGetDefaultIMEWnd.restype = wintypes.HWND

pyautogui.FAILSAFE = True  # 鼠标甩到屏幕左上角可紧急中止下一次操作
pyautogui.PAUSE = 0.05

TOKEN = (os.environ.get("PC_AGENT_TOKEN") or "").strip()

ALLOWED_KEYS = {
    "enter", "esc", "tab", "space", "backspace", "delete",
    "up", "down", "left", "right", "home", "end",
    "pageup", "pagedown", "ctrl", "alt", "shift",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
}
HARD_BLOCKED_COMBOS = {
    frozenset(("win", "r")),
    frozenset(("win", "l")),
    frozenset(("win", "x")),
    frozenset(("ctrl", "alt", "delete")),
    frozenset(("ctrl", "esc")),
    frozenset(("ctrl", "shift", "esc")),
}
CONTROLLED_CONFIRM_COMBOS = {
    frozenset(("alt", "f4")),
}
BLOCKED_COMBOS = HARD_BLOCKED_COMBOS


def _normalize_combo_token(k: str) -> str:
    kl = k.lower()
    if kl in ("win", "winleft", "winright", "lwin", "rwin"):
        return "win"
    if kl == "del":
        return "delete"
    return kl


def _classify_and_validate_keys(keys):
    """对 /key 与 /batch.key 执行统一三档分级校验：
    返回 (tier, norm_keys, err_tuple)
    tier: 'hard_blocked' | 'invalid' | 'controlled_confirm' | 'allowed'
    """
    if not isinstance(keys, list) or not (1 <= len(keys) <= 4) or not all(isinstance(k, str) for k in keys):
        return "invalid", None, ("bad_params", "keys 必须是 1-4 个字符串的列表", 400)
    if any(k == "" for k in keys):
        return "invalid", None, ("bad_params", "按键不能为空字符串", 400)

    combo_set = frozenset(_normalize_combo_token(k) for k in keys)
    if any(combo <= combo_set for combo in HARD_BLOCKED_COMBOS):
        return "hard_blocked", None, ("blocked_key_combo", "该高危组合键已被硬拦截，禁止执行", 403)

    norm_keys = [k.lower() if len(k) > 1 else k for k in keys]
    if any(k not in ALLOWED_KEYS and not (len(k) == 1 and 32 <= ord(k) <= 126) for k in norm_keys):
        return "invalid", None, ("bad_params", "按键不在允许列表", 400)

    if any(combo <= combo_set for combo in CONTROLLED_CONFIRM_COMBOS):
        return "controlled_confirm", [k.lower() for k in norm_keys], None

    return "allowed", norm_keys, None

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024  # 限制请求体上限防 base64 OOM
ACTION_LOCK = threading.Lock()
_rate_hits = defaultdict(deque)
_rate_lock = threading.Lock()
_batch_lock = threading.Lock()
_batch_cache = {}  # request_id -> {"ts": float, "in_flight": bool, "resp": dict, "status": int}


def _detect_optional_components() -> dict:
    """启动时探测一次可选依赖与 UIA 基础条件（不在主进程加载 COM，不向窗口发激活信号）。"""
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    core_dll = sys.platform == "win32" and os.path.exists(
        os.path.join(sys_root, "System32", "UIAutomationCore.dll")
    )
    comtypes_installed = importlib.util.find_spec("comtypes") is not None
    worker_exists = os.path.exists(UIA_WORKER_SCRIPT)
    if core_dll and comtypes_installed and worker_exists:
        uia_info = {
            "available": True,
            "core_dll": True,
            "comtypes_installed": True,
            "worker_script": True,
            "reason": "ready",
        }
    elif not core_dll:
        uia_info = {
            "available": False,
            "core_dll": False,
            "comtypes_installed": comtypes_installed,
            "worker_script": worker_exists,
            "reason": "UIAutomationCore.dll missing or non-Windows",
        }
    elif not comtypes_installed:
        uia_info = {
            "available": False,
            "core_dll": True,
            "comtypes_installed": False,
            "worker_script": worker_exists,
            "reason": "comtypes not installed",
        }
    else:
        uia_info = {
            "available": False,
            "core_dll": True,
            "comtypes_installed": True,
            "worker_script": False,
            "reason": "uia_worker.py missing",
        }

    ocr_candidates = ("rapidocr_onnxruntime", "rapidocr", "easyocr", "pytesseract")
    ocr_engines = [name for name in ocr_candidates if importlib.util.find_spec(name) is not None]
    return {
        "uia": uia_info,
        "optional_components": {
            "ocr": {"installed": len(ocr_engines) > 0, "engines": ocr_engines},
            "ui_tars": {"installed": False},
        },
    }


_COMPONENT_STATUS = _detect_optional_components()


def _resolve_worker_python() -> str:
    """若主进程为 pythonw.exe，优先选用同目录 python.exe + CREATE_NO_WINDOW 保障管道稳定。"""
    exe = sys.executable
    if exe.lower().endswith("pythonw.exe"):
        sibling = exe[:-5] + ".exe"
        if os.path.exists(sibling):
            return sibling
    return exe


class UiaWorkerManager:
    """管理独立 UIA 子进程 worker：串行查询、硬超时强杀隔离、崩溃自动清理与重启。"""

    def __init__(self, script_path: str):
        self._script_path = script_path
        self._lock = threading.Lock()
        self._proc = None
        self._q = None
        self._reader_thread = None
        # 供 /health 无锁读取的原子状态快照
        self.worker_pid = None
        self.worker_alive = False
        self.worker_restarts = 0
        self.last_error = None
        # P2c 运行计数（仅数值摘要，无明文）
        self.probe_count = 0
        self.hung_isolated_count = 0
        self.invoke_count = 0
        self.set_value_count = 0
        self.password_blocked_count = 0
        self.noop_detected_count = 0

    def _cleanup_locked(self, count_restart: bool = False) -> None:
        proc = self._proc
        self._proc = None
        self._q = None
        self._reader_thread = None
        self.worker_alive = False
        self.worker_pid = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    if sys.platform == "win32":
                        # .venv\Scripts\python.exe 会拉起子 python.exe，必须按进程树强杀避免残留孤儿进程
                        try:
                            subprocess.run(
                                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=2.0,
                                creationflags=_CREATE_NO_WINDOW,
                            )
                        except Exception:
                            proc.kill()
                    else:
                        proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            pass
            except Exception:
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if count_restart:
                self.worker_restarts += 1

    def _reader_loop(self, proc, q: queue.Queue) -> None:
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    q.put(json.loads(line))
                except Exception:
                    continue
        except Exception:
            pass
        finally:
            q.put({"ev": "eof"})

    def _ensure_started_locked(self) -> tuple:
        if self._proc is not None and self._proc.poll() is None:
            return True, None
        # 若先前进程意外退出，先清理残留句柄与状态并记录重启计数
        had_prev = self._proc is not None
        if had_prev:
            self._cleanup_locked(count_restart=True)
        env = {k: v for k, v in os.environ.items() if k != "PC_AGENT_TOKEN"}
        env["PYTHONIOENCODING"] = "utf-8"
        flags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(
                [_resolve_worker_python(), "-u", self._script_path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=BASE_DIR,
                env=env,
                creationflags=flags,
            )
        except Exception as e:
            self.last_error = f"spawn_failed: {e}"
            return False, self.last_error

        q = queue.Queue()
        rt = threading.Thread(target=self._reader_loop, args=(proc, q), daemon=True)
        rt.start()
        self._proc = proc
        self._q = q
        self._reader_thread = rt
        self.worker_pid = int(proc.pid)
        self.worker_alive = True

        deadline = time.monotonic() + UIA_WORKER_STARTUP_TIMEOUT_S
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self._cleanup_locked(count_restart=True)
                self.last_error = "worker_startup_timeout"
                return False, self.last_error
            try:
                msg = q.get(timeout=rem)
            except queue.Empty:
                self._cleanup_locked(count_restart=True)
                self.last_error = "worker_startup_timeout"
                return False, self.last_error
            ev = msg.get("ev")
            if ev == "ready":
                self.last_error = None
                return True, None
            if ev in ("fatal", "eof"):
                detail = msg.get("detail") or "worker_exited_during_startup"
                self._cleanup_locked(count_restart=True)
                self.last_error = detail
                return False, detail

    def query_elements(
        self,
        hwnd: int,
        sw: int,
        sh: int,
        role=None,
        name_contains=None,
        max_depth: int = UIA_DEFAULT_MAX_DEPTH,
        limit: int = UIA_DEFAULT_LIMIT,
        timeout_s: float = UIA_DEFAULT_TIMEOUT_S,
        prefer_focused: bool = True,
    ) -> dict:
        if not _COMPONENT_STATUS["uia"]["available"]:
            return {
                "ok": False,
                "error": "uia_unavailable",
                "detail": _COMPONENT_STATUS["uia"]["reason"],
                "elements": [],
                "truncated": False,
            }
        # 若另一 UIA 查询正占锁，只在剩余 timeout 内等锁，防止排队拖穿请求超时
        req_deadline = time.monotonic() + timeout_s
        if not self._lock.acquire(timeout=max(0.05, timeout_s)):
            return {
                "ok": False,
                "error": "uia_timeout",
                "detail": "上一个 UIA 查询尚未结束（等待worker锁超时）",
                "elements": [],
                "truncated": True,
            }
        elements = []
        try:
            ok_start, start_err = self._ensure_started_locked()
            if not ok_start:
                return {
                    "ok": False,
                    "error": "uia_worker_error",
                    "detail": f"UIA worker 启动失败: {start_err}",
                    "elements": [],
                    "truncated": False,
                }
            # 丢弃任何先前残留的迟到消息
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break

            rid = uuid.uuid4().hex[:12]
            rem_query = max(0.1, req_deadline - time.monotonic())
            payload = {
                "cmd": "elements",
                "req_id": rid,
                "hwnd": int(hwnd),
                "sw": int(sw),
                "sh": int(sh),
                "role": role,
                "name_contains": name_contains,
                "max_depth": int(max_depth),
                "limit": int(limit),
                "timeout_s": rem_query,
                "prefer_focused": bool(prefer_focused),
            }
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=True) + "\n")
                self._proc.stdin.flush()
            except Exception as e:
                self._cleanup_locked(count_restart=True)
                self.last_error = f"stdin_write_failed: {e}"
                return {
                    "ok": False,
                    "error": "uia_worker_error",
                    "detail": "UIA worker 管道已断开，已清理并将在下次查询重启",
                    "elements": [],
                    "truncated": False,
                }

            while True:
                rem = req_deadline - time.monotonic()
                if rem <= 0:
                    self._cleanup_locked(count_restart=True)
                    self.last_error = "uia_timeout"
                    return {
                        "ok": False,
                        "error": "uia_timeout",
                        "detail": f"UIA 查询超时（{timeout_s:.1f}s），已终止并重置 worker，返回已收集部分结果",
                        "elements": elements,
                        "truncated": True,
                    }
                try:
                    msg = self._q.get(timeout=rem)
                except queue.Empty:
                    self._cleanup_locked(count_restart=True)
                    self.last_error = "uia_timeout"
                    return {
                        "ok": False,
                        "error": "uia_timeout",
                        "detail": f"UIA 查询超时（{timeout_s:.1f}s），已终止并重置 worker，返回已收集部分结果",
                        "elements": elements,
                        "truncated": True,
                    }
                ev = msg.get("ev")
                if ev == "eof":
                    self._cleanup_locked(count_restart=True)
                    self.last_error = "worker_crashed"
                    return {
                        "ok": False,
                        "error": "uia_worker_error",
                        "detail": "UIA worker 意外退出，已清理句柄与进程并将在下次查询重启",
                        "elements": elements,
                        "truncated": len(elements) > 0,
                    }
                if msg.get("req_id") != rid:
                    # 丢弃任何非本请求的迟到输出
                    continue
                if ev == "el":
                    if len(elements) < limit:
                        elements.append(msg["el"])
                elif ev == "done":
                    timed_out = bool(msg.get("timed_out", False))
                    truncated = bool(msg.get("truncated", False))
                    if timed_out:
                        self.last_error = "uia_timeout"
                        return {
                            "ok": False,
                            "error": "uia_timeout",
                            "detail": f"UIA 遍历达时限（{timeout_s:.1f}s），已返回部分结果",
                            "elements": elements,
                            "truncated": True,
                            "meta": {
                                "visited": msg.get("visited", 0),
                                "root_mode": msg.get("root_mode", "window"),
                            },
                        }
                    self.last_error = None
                    if not elements:
                        return {
                            "ok": False,
                            "error": "uia_empty",
                            "detail": "未查到可交互 UIA 元素，建议降级使用 GET /shot?grid=1 或 GET /crop",
                            "elements": [],
                            "truncated": False,
                            "meta": {
                                "visited": msg.get("visited", 0),
                                "root_mode": msg.get("root_mode", "window"),
                            },
                        }
                    return {
                        "ok": True,
                        "elements": elements,
                        "truncated": truncated,
                        "meta": {
                            "visited": msg.get("visited", 0),
                            "root_mode": msg.get("root_mode", "window"),
                        },
                    }
                elif ev == "err":
                    err_code = msg.get("error") or "uia_worker_error"
                    self.last_error = err_code
                    return {
                        "ok": False,
                        "error": err_code,
                        "detail": msg.get("detail") or "UIA 查询失败",
                        "elements": elements,
                        "truncated": False,
                    }
        finally:
            self._lock.release()

    def _run_single_cmd_locked(self, cmd: str, payload: dict, req_deadline: float, expected_ev: str, is_probe: bool = False) -> dict:
        """在持锁前提下向子进程发送单次命令并等待指定结束事件（超时按进程树强杀，0 次重试）。"""
        ok_start, start_err = self._ensure_started_locked()
        if not ok_start:
            return {
                "ok": False,
                "error": "uia_worker_unavailable" if is_probe else "uia_worker_restarting",
                "detail": f"UIA worker 启动失败: {start_err}",
            }
        # 丢弃任何先前残留的迟到消息
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

        rid = uuid.uuid4().hex[:12]
        req_obj = dict(payload)
        req_obj["cmd"] = cmd
        req_obj["req_id"] = rid
        try:
            self._proc.stdin.write(json.dumps(req_obj, ensure_ascii=True) + "\n")
            self._proc.stdin.flush()
        except Exception as e:
            self._cleanup_locked(count_restart=True)
            self.last_error = f"stdin_write_failed: {e}"
            return {
                "ok": False,
                "error": "uia_worker_unavailable" if is_probe else "uia_worker_restarting",
                "detail": "UIA worker 管道断开，已清理并将在下次调用重启",
            }

        while True:
            rem = req_deadline - time.monotonic()
            if rem <= 0:
                self._cleanup_locked(count_restart=True)
                self.last_error = "hung_isolated" if is_probe else "uia_timeout"
                return {"ok": False, "error": self.last_error, "hung": True, "detail": "UIA worker 超时挂死，已强杀进程树隔离"}
            try:
                msg = self._q.get(timeout=rem)
            except queue.Empty:
                self._cleanup_locked(count_restart=True)
                self.last_error = "hung_isolated" if is_probe else "uia_timeout"
                return {"ok": False, "error": self.last_error, "hung": True, "detail": "UIA worker 超时挂死，已强杀进程树隔离"}
            ev = msg.get("ev")
            if ev == "eof":
                self._cleanup_locked(count_restart=True)
                self.last_error = "worker_crashed"
                return {
                    "ok": False,
                    "error": "uia_worker_unavailable" if is_probe else "uia_worker_restarting",
                    "detail": "UIA worker 意外退出，已清理句柄并将在下次调用重启",
                }
            if msg.get("req_id") != rid:
                continue
            if ev == expected_ev:
                self.last_error = None
                return {"ok": True, "msg": msg}
            if ev == "err":
                err_code = msg.get("error") or "uia_worker_error"
                self.last_error = err_code
                return {"ok": False, "error": err_code, "detail": msg.get("detail") or "UIA 操作失败"}

    def probe(self, hwnd: int, timeout_ms: int = UIA_PROBE_DEFAULT_TIMEOUT_MS) -> dict:
        """在独立 worker 中发送非阻塞 WM_GETOBJECT 预热探针；卡死超 timeout_ms+500ms 强杀返 hung_isolated。"""
        self.probe_count += 1
        if not _COMPONENT_STATUS["uia"]["available"]:
            return {
                "ok": False,
                "error": "uia_worker_unavailable",
                "detail": _COMPONENT_STATUS["uia"]["reason"],
            }
        hard_timeout_s = (timeout_ms / 1000.0) + UIA_WORKER_HUNG_GRACE_S
        req_deadline = time.monotonic() + hard_timeout_s
        if not self._lock.acquire(timeout=max(0.05, hard_timeout_s)):
            return {
                "ok": False,
                "error": "uia_worker_unavailable",
                "detail": "UIA worker 正被上一请求占用",
            }
        try:
            r = self._run_single_cmd_locked(
                "probe",
                {"hwnd": int(hwnd), "timeout_ms": int(timeout_ms)},
                req_deadline,
                "probe_done",
                is_probe=True,
            )
            if not r["ok"]:
                if r.get("hung"):
                    self.hung_isolated_count += 1
                    return {
                        "ok": True,
                        "hwnd": int(hwnd),
                        "state": "hung_isolated",
                        "wm_getobject_ok": False,
                        "root_accessible": False,
                    }
                return r
            m = r["msg"]
            return {
                "ok": True,
                "hwnd": int(hwnd),
                "state": m.get("state", "empty"),
                "wm_getobject_ok": bool(m.get("wm_getobject_ok", False)),
                "root_accessible": bool(m.get("root_accessible", False)),
                "interactive_sample_count": int(m.get("interactive_sample_count", 0)),
                "elapsed_ms": m.get("elapsed_ms"),
            }
        finally:
            self._lock.release()

    def invoke(self, hwnd: int, runtime_id_hash: str, timeout_ms: int = UIA_ACTION_DEFAULT_TIMEOUT_MS, max_depth: int = 8) -> dict:
        """按 runtime_id_hash 执行 UIA InvokePattern.Invoke()（严格 0 次自动重试）。"""
        self.invoke_count += 1
        if not _COMPONENT_STATUS["uia"]["available"]:
            return {
                "ok": False,
                "error": "uia_worker_restarting",
                "detail": _COMPONENT_STATUS["uia"]["reason"],
            }
        hard_timeout_s = (timeout_ms / 1000.0) + UIA_ACTION_HARD_GRACE_S
        req_deadline = time.monotonic() + hard_timeout_s
        if not self._lock.acquire(timeout=max(0.05, timeout_ms / 1000.0)):
            return {"ok": False, "error": "uia_timeout", "detail": "等待 UIA worker 锁超时"}
        try:
            r = self._run_single_cmd_locked(
                "invoke",
                {
                    "hwnd": int(hwnd),
                    "runtime_id_hash": runtime_id_hash,
                    "timeout_s": timeout_ms / 1000.0,
                    "max_depth": int(max_depth),
                },
                req_deadline,
                "invoke_done",
                is_probe=False,
            )
            if not r["ok"]:
                return r
            return {"ok": True, "msg": r["msg"]}
        finally:
            self._lock.release()

    def set_value(self, hwnd: int, runtime_id_hash: str, value: str, timeout_ms: int = UIA_ACTION_DEFAULT_TIMEOUT_MS, max_depth: int = 8) -> dict:
        """按 runtime_id_hash 执行 UIA ValuePattern.SetValue()（密码框 403 硬拒，0 次重试，不记录 value）。"""
        self.set_value_count += 1
        if not _COMPONENT_STATUS["uia"]["available"]:
            return {
                "ok": False,
                "error": "uia_worker_restarting",
                "detail": _COMPONENT_STATUS["uia"]["reason"],
            }
        hard_timeout_s = (timeout_ms / 1000.0) + UIA_ACTION_HARD_GRACE_S
        req_deadline = time.monotonic() + hard_timeout_s
        if not self._lock.acquire(timeout=max(0.05, timeout_ms / 1000.0)):
            return {"ok": False, "error": "uia_timeout", "detail": "等待 UIA worker 锁超时"}
        try:
            r = self._run_single_cmd_locked(
                "set_value",
                {
                    "hwnd": int(hwnd),
                    "runtime_id_hash": runtime_id_hash,
                    "value": value,
                    "timeout_s": timeout_ms / 1000.0,
                    "max_depth": int(max_depth),
                },
                req_deadline,
                "set_value_done",
                is_probe=False,
            )
            if not r["ok"]:
                return r
            return {"ok": True, "msg": r["msg"]}
        finally:
            self._lock.release()

    def status_snapshot(self) -> dict:
        base = dict(_COMPONENT_STATUS["uia"])
        base.update({
            "worker_alive": self.worker_alive,
            "worker_pid": self.worker_pid,
            "worker_restarts": self.worker_restarts,
            "last_error": self.last_error,
        })
        return base

    def shutdown(self) -> None:
        if self._lock.acquire(timeout=1.0):
            try:
                self._cleanup_locked(count_restart=False)
            finally:
                self._lock.release()
        else:
            self._cleanup_locked(count_restart=False)


class UiaSnapshotStore:
    """内存态 UIA element_ref 快照存储（TTL 30s，绑定 hwnd + snapshot_id + runtime_id_hash）。"""

    def __init__(self, ttl_ms: int = UIA_SNAPSHOT_TTL_MS, max_entries: int = UIA_SNAPSHOT_MAX):
        self._ttl_ms = int(ttl_ms)
        self._max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._snaps = {}
        self._scroll_epochs = {}  # hwnd -> int 滚动代数

    def _evict_locked(self, now_mono: float) -> None:
        expired = [sid for sid, ent in self._snaps.items() if now_mono >= ent["mono_exp"]]
        for sid in expired:
            self._snaps.pop(sid, None)
        if len(self._snaps) >= self._max_entries:
            oldest = sorted(self._snaps.items(), key=lambda kv: kv[1]["mono_created"])
            for sid, _ in oldest[: len(self._snaps) - self._max_entries + 1]:
                self._snaps.pop(sid, None)

    def get_scroll_epoch(self, hwnd: int) -> int:
        with self._lock:
            return int(self._scroll_epochs.get(int(hwnd), 0))

    def create(self, hwnd: int, raw_elements: list, max_depth: int) -> tuple:
        """从 worker 元素清单生成 snapshot_id，剔除内部键并注入三元组 element_ref（含 scroll_epoch）。"""
        now_mono = time.monotonic()
        now_ms = int(time.time() * 1000)
        snap_id = f"u_{uuid.uuid4().hex[:16]}"
        h = int(hwnd)
        with self._lock:
            cur_epoch = int(self._scroll_epochs.get(h, 0))
            by_hash = {}
            public_elements = []
            for raw_el in raw_elements:
                el = dict(raw_el)
                rid_hash = el.pop("_runtime_id_hash", "") or ""
                if rid_hash:
                    el["element_ref"] = {
                        "hwnd": h,
                        "snapshot_id": snap_id,
                        "runtime_id_hash": rid_hash,
                        "scroll_epoch": cur_epoch,
                    }
                    by_hash[rid_hash] = {
                        "role": el.get("role"),
                        "rect_px": list(el.get("rect_px") or [0, 0, 0, 0]),
                        "enabled": bool(el.get("enabled", True)),
                    }
                else:
                    el["element_ref"] = None
                public_elements.append(el)

            self._evict_locked(now_mono)
            self._snaps[snap_id] = {
                "snapshot_id": snap_id,
                "hwnd": h,
                "scroll_epoch": cur_epoch,
                "created_at_ms": now_ms,
                "expires_at_ms": now_ms + self._ttl_ms,
                "mono_created": now_mono,
                "mono_exp": now_mono + (self._ttl_ms / 1000.0),
                "max_depth": int(max_depth),
                "elements": by_hash,
            }
        return snap_id, self._ttl_ms, public_elements

    def validate_ref(self, hwnd: int, snapshot_id: str, runtime_id_hash: str, scroll_epoch=None) -> tuple:
        """校验 (hwnd, snapshot_id, runtime_id_hash) 与 scroll_epoch / TTL，失败返 stale_element_ref。"""
        now_mono = time.monotonic()
        h = int(hwnd)
        with self._lock:
            self._evict_locked(now_mono)
            cur_epoch = int(self._scroll_epochs.get(h, 0))
            if scroll_epoch is not None and int(scroll_epoch) != cur_epoch:
                return None, ("stale_element_ref", "窗口已发生滚动（scroll_epoch 过期），请重新调用 GET /elements")
            ent = self._snaps.get(snapshot_id)
            if ent is None or now_mono >= ent["mono_exp"]:
                return None, ("stale_element_ref", "snapshot_id 不存在或已过期，请重新调用 GET /elements")
            if ent["hwnd"] != h:
                return None, ("stale_element_ref", "element_ref.hwnd 与快照绑定窗口不一致，请重新调用 GET /elements")
            if int(ent.get("scroll_epoch", 0)) != cur_epoch:
                return None, ("stale_element_ref", "窗口已发生滚动，旧快照已失效，请重新调用 GET /elements")
            meta = ent["elements"].get(runtime_id_hash)
            if meta is None:
                return None, ("stale_element_ref", "element_ref.runtime_id_hash 未在快照中登记，请重新调用 GET /elements")
            return {"meta": dict(meta), "max_depth": max(8, ent["max_depth"])}, None

    def invalidate_hwnd(self, hwnd: int) -> int:
        h = int(hwnd)
        with self._lock:
            new_epoch = int(self._scroll_epochs.get(h, 0)) + 1
            self._scroll_epochs[h] = new_epoch
            gone = [sid for sid, ent in self._snaps.items() if ent["hwnd"] == h]
            for sid in gone:
                self._snaps.pop(sid, None)
            return new_epoch

    def size(self) -> int:
        return len(self._snaps)


UIA_WORKER = UiaWorkerManager(UIA_WORKER_SCRIPT)
UIA_SNAPSHOT_STORE = UiaSnapshotStore()
CONFIRM_STORE = ConfirmStore()
TRANSFER_MGR = TransferFileManager(TRANSFER_DIR, CONFIRM_STORE)
CLIPBOARD_MGR = ClipboardManager()
SHOT_MARK_STORE = ShotMarkStore()
atexit.register(UIA_WORKER.shutdown)
atexit.register(CLIPBOARD_MGR.shutdown)


def validate_startup_config():
    """启动自检：强制仅允许绑定 127.0.0.1:8765，并校验 TOKEN 长度。"""
    raw_host = (os.environ.get("PC_AGENT_HOST") or BOUND_HOST).strip()
    raw_port = (os.environ.get("PC_AGENT_PORT") or str(BOUND_PORT)).strip()
    if raw_host != BOUND_HOST:
        raise SystemExit(f"拒绝启动：服务仅允许绑定 {BOUND_HOST}，禁止 {raw_host}")
    if raw_port != str(BOUND_PORT):
        raise SystemExit(f"拒绝启动：服务仅允许绑定端口 {BOUND_PORT}，禁止 {raw_port}")
    if len(TOKEN) < 32:
        raise SystemExit("拒绝启动：PC_AGENT_TOKEN 未设置或太短（至少 32 字符）")
    return BOUND_HOST, BOUND_PORT


def log(action: str) -> None:
    # 只记动作类型与结果摘要，不记截图、输入文本、剪贴板、文件内容或 TOKEN
    print(f"[{time.strftime('%H:%M:%S')}] {request.remote_addr} {action}", flush=True)


def api_error(code: str, detail: str, status: int = 400, **extra):
    payload = {"ok": False, "error": code, "detail": detail}
    payload.update(extra)
    return jsonify(payload), status


def _classify_rate_limit(path: str):
    """分路由限流分层：/health 豁免；/file、/batch、/elements 走重负载桶；其余走常规桶。"""
    if path in RATE_LIMIT_EXEMPT_PATHS:
        return "exempt", None
    if path in RATE_LIMIT_HEAVY_PATHS:
        return "heavy", RATE_LIMIT_HEAVY_PER_MIN
    return "standard", RATE_LIMIT_PER_MIN


@app.before_request
def guard():
    """统一鉴权 + 分路由限流，避免任何路由漏检。401 不泄露细节。"""
    provided = request.headers.get("X-Token", "")
    if len(TOKEN) < 32 or not hmac.compare_digest(provided, TOKEN):
        time.sleep(0.3)
        return api_error("unauthorized", "鉴权失败", 401)
    bucket, limit = _classify_rate_limit(request.path)
    if limit is None:
        return None
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits[(request.remote_addr, bucket)]
        while hits and now - hits[0] > RATE_LIMIT_WINDOW_S:
            hits.popleft()
        if len(hits) >= limit:
            retry_after_ms = max(1, int(math.ceil((RATE_LIMIT_WINDOW_S - (now - hits[0])) * 1000.0)))
            return api_error("rate_limited", "请求太频繁", 429, retry_after_ms=retry_after_ms)
        hits.append(now)
    return None


@contextmanager
def action_slot():
    """键鼠/激活操作互斥：并发请求直接 409，不排队串台。"""
    if not ACTION_LOCK.acquire(blocking=False):
        yield False
        return
    try:
        yield True
    finally:
        ACTION_LOCK.release()


def get_json_dict():
    d = request.get_json(force=True, silent=True)
    return d if isinstance(d, dict) else None


def is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _parse_float_param(name: str, default=None, required: bool = False) -> float:
    raw = request.args.get(name, None)
    if raw is None or raw == "":
        if required:
            raise ValueError(f"缺少参数 {name}")
        return float(default)
    try:
        val = float(raw)
    except ValueError as e:
        raise ValueError(f"参数 {name} 必须是数字") from e
    if not math.isfinite(val):
        raise ValueError(f"参数 {name} 必须是有限数字")
    return val


def _parse_int_param(name: str, default: int, min_val: int, max_val: int) -> int:
    raw = request.args.get(name, None)
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError as e:
        raise ValueError(f"参数 {name} 必须是整数") from e
    if val < min_val or val > max_val:
        raise ValueError(f"参数 {name} 必须在 {min_val}-{max_val} 之间")
    return val


def _get_screen_size():
    if sys.platform == "win32":
        w = _user32.GetSystemMetrics(0)
        h = _user32.GetSystemMetrics(1)
        if w > 0 and h > 0:
            return int(w), int(h)
    sz = pyautogui.size()
    return int(sz.width), int(sz.height)


def to_pixel(nx, ny):
    if not (is_number(nx) and is_number(ny)):
        raise ValueError("坐标必须是数字")
    if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
        raise ValueError("坐标必须在 0-1000 之间")
    w, h = _get_screen_size()
    x = min(max(round(nx / 1000 * (w - 1)), 1), w - 2)
    y = min(max(round(ny / 1000 * (h - 1)), 1), h - 2)
    return x, y


def _rect_px_to_norm(rect_px, sw: int, sh: int):
    left, top, right, bottom = rect_px
    return [
        min(max(round(left / sw * 1000), 0), 1000),
        min(max(round(top / sh * 1000), 0), 1000),
        min(max(round(right / sw * 1000), 0), 1000),
        min(max(round(bottom / sh * 1000), 0), 1000),
    ]


def _norm_rect_to_px(rect_norm, sw: int, sh: int):
    if not isinstance(rect_norm, list) or len(rect_norm) != 4 or not all(is_number(v) for v in rect_norm):
        raise ValueError("region 必须是 4 元素数字数组 [x0,y0,x1,y1]")
    x0, y0, x1, y1 = [float(v) for v in rect_norm]
    if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
        raise ValueError("region 坐标必须在 0-1000 且满足 x0<x1, y0<y1")
    px0 = max(0, min(sw - 1, round(x0 / 1000.0 * sw)))
    py0 = max(0, min(sh - 1, round(y0 / 1000.0 * sh)))
    px1 = max(px0 + 1, min(sw, round(x1 / 1000.0 * sw)))
    py1 = max(py0 + 1, min(sh, round(y1 / 1000.0 * sh)))
    return [px0, py0, px1, py1]


def _get_window_title(hwnd: int) -> str:
    if sys.platform != "win32" or not hwnd:
        return ""
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _is_window_cloaked(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    cloaked = wintypes.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
    )
    return hr == 0 and cloaked.value != 0


def _get_window_rect_px(hwnd: int, minimized: bool):
    r = _RECT()
    if minimized:
        wp = _WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
        if _user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
            rn = wp.rcNormalPosition
            return [int(rn.left), int(rn.top), int(rn.right), int(rn.bottom)]
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)
    )
    if hr == 0:
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    if _user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    return [0, 0, 0, 0]


def _get_window_app(hwnd: int) -> str:
    if sys.platform != "win32" or not hwnd:
        return ""
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    proc = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not proc:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if _kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        _kernel32.CloseHandle(proc)


def _build_window_info(hwnd: int, fg_hwnd: int, sw: int, sh: int) -> dict:
    minimized = bool(_user32.IsIconic(hwnd))
    rect_px = _get_window_rect_px(hwnd, minimized)
    rect_norm = _rect_px_to_norm(rect_px, sw, sh)
    return {
        "handle": int(hwnd),
        "title": _get_window_title(hwnd),
        "app": _get_window_app(hwnd),
        "foreground": int(hwnd) == int(fg_hwnd or 0),
        "rect_norm": rect_norm,
        "rect_px": rect_px,
        "minimized": minimized,
    }


def _enumerate_windows():
    if sys.platform != "win32":
        return []
    sw, sh = _get_screen_size()
    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    collected = []

    def _cb(hwnd, _lparam):
        if not hwnd or not _user32.IsWindowVisible(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        title = _get_window_title(hwnd)
        if not title.strip():
            return True
        minimized = bool(_user32.IsIconic(hwnd))
        rect_px = _get_window_rect_px(hwnd, minimized)
        if not minimized and (rect_px[2] <= rect_px[0] or rect_px[3] <= rect_px[1]):
            return True
        collected.append({
            "handle": int(hwnd),
            "title": title,
            "app": _get_window_app(hwnd),
            "foreground": int(hwnd) == fg_hwnd,
            "rect_norm": _rect_px_to_norm(rect_px, sw, sh),
            "rect_px": rect_px,
            "minimized": minimized,
        })
        return True

    cb = _EnumWindowsProc(_cb)
    _user32.EnumWindows(cb, 0)
    collected.sort(key=lambda w: not w["foreground"])
    return collected


def _resolve_target_window(window_spec):
    """解析 window 参数（None=前台，整数/数字串=句柄，字符串=标题子串）。"""
    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    if window_spec is None or (isinstance(window_spec, str) and not window_spec.strip()):
        if not fg_hwnd:
            return None, "当前无前台窗口"
        return {"handle": fg_hwnd, "title": _get_window_title(fg_hwnd), "foreground": True}, None
    if isinstance(window_spec, int) and not isinstance(window_spec, bool):
        if window_spec <= 0 or not _user32.IsWindow(window_spec):
            return None, f"窗口句柄不存在: {window_spec}"
        return {"handle": window_spec, "title": _get_window_title(window_spec), "foreground": window_spec == fg_hwnd}, None
    if isinstance(window_spec, str):
        s = window_spec.strip()
        if len(s) > MAX_TITLE_QUERY_LEN:
            raise ValueError("window 参数长度超过 200 字符")
        if s.isdigit():
            h = int(s)
            if h <= 0 or not _user32.IsWindow(h):
                return None, f"窗口句柄不存在: {h}"
            return {"handle": h, "title": _get_window_title(h), "foreground": h == fg_hwnd}, None
        needle = s.lower()
        wins = _enumerate_windows()
        matches = [w for w in wins if needle in w["title"].lower()]
        if not matches:
            return None, "未找到匹配标题的可见窗口"
        matches.sort(key=lambda w: (w["minimized"], not w["foreground"]))
        m = matches[0]
        return {"handle": m["handle"], "title": m["title"], "foreground": m["foreground"]}, None
    raise ValueError("window 参数必须是句柄整数或标题子串")


def _is_hwnd_responsive(hwnd: int, timeout_ms: int = 100) -> bool:
    if not hwnd:
        return False
    res = ctypes.c_size_t(0)
    ok = _user32.SendMessageTimeoutW(
        hwnd, _WM_NULL, 0, 0, _SMTO_ABORTIFHUNG, timeout_ms, ctypes.byref(res)
    )
    return bool(ok)


def _activate_window_win32(hwnd: int, timeout_s: float = ACTIVATE_TIMEOUT_S):
    if _user32.IsIconic(hwnd):
        _user32.ShowWindowAsync(hwnd, _SW_RESTORE)
    _user32.SetForegroundWindow(hwnd)
    time.sleep(0.03)
    if int(_user32.GetForegroundWindow() or 0) != int(hwnd):
        cur_tid = _kernel32.GetCurrentThreadId()
        fg_hwnd = int(_user32.GetForegroundWindow() or 0)
        fg_ok = _is_hwnd_responsive(fg_hwnd, 100)
        tgt_ok = _is_hwnd_responsive(hwnd, 100)
        attached = []
        try:
            # 仅对响应正常的线程 AttachThreadInput，避免目标窗口卡死拖死服务
            if fg_ok:
                fg_tid = _user32.GetWindowThreadProcessId(fg_hwnd, None)
                if fg_tid and fg_tid != cur_tid and fg_tid not in attached:
                    if _user32.AttachThreadInput(cur_tid, fg_tid, True):
                        attached.append(fg_tid)
            if tgt_ok:
                tgt_tid = _user32.GetWindowThreadProcessId(hwnd, None)
                if tgt_tid and tgt_tid != cur_tid and tgt_tid not in attached:
                    if _user32.AttachThreadInput(cur_tid, tgt_tid, True):
                        attached.append(tgt_tid)
                _user32.BringWindowToTop(hwnd)
                if not _user32.IsIconic(hwnd):
                    _user32.ShowWindowAsync(hwnd, _SW_SHOW)
            _user32.SetForegroundWindow(hwnd)
        finally:
            for tid in reversed(attached):
                _user32.AttachThreadInput(cur_tid, tid, False)

    deadline = time.monotonic() + timeout_s
    while True:
        cur_fg = int(_user32.GetForegroundWindow() or 0)
        if cur_fg == int(hwnd):
            return True, cur_fg
        if time.monotonic() >= deadline:
            return False, cur_fg
        time.sleep(ACTIVATE_POLL_INTERVAL_S)


def _query_todesk_status() -> dict:
    if sys.platform != "win32":
        return {
            "service_name": "ToDesk_Service",
            "service_status": "not_windows",
            "processes": [],
            "running": False,
        }
    service_status = "unknown"
    scm = _advapi32.OpenSCManagerW(None, None, _SC_MANAGER_CONNECT)
    if scm:
        try:
            svc = _advapi32.OpenServiceW(scm, "ToDesk_Service", _SERVICE_QUERY_STATUS)
            if not svc:
                err = ctypes.get_last_error()
                service_status = (
                    "not_installed" if err == _ERROR_SERVICE_DOES_NOT_EXIST else f"error_{err}"
                )
            else:
                try:
                    ssp = _SERVICE_STATUS_PROCESS()
                    needed = wintypes.DWORD(0)
                    if _advapi32.QueryServiceStatusEx(
                        svc,
                        _SC_STATUS_PROCESS_INFO,
                        ctypes.byref(ssp),
                        ctypes.sizeof(ssp),
                        ctypes.byref(needed),
                    ):
                        service_status = _SERVICE_STATE_MAP.get(
                            ssp.dwCurrentState, f"state_{ssp.dwCurrentState}"
                        )
                finally:
                    _advapi32.CloseServiceHandle(svc)
        finally:
            _advapi32.CloseServiceHandle(scm)

    procs = []
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap and snap != _INVALID_HANDLE_VALUE:
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    exe = entry.szExeFile
                    if "todesk" in exe.lower():
                        procs.append({"pid": int(entry.th32ProcessID), "name": exe})
                    if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            _kernel32.CloseHandle(snap)

    return {
        "service_name": "ToDesk_Service",
        "service_status": service_status,
        "processes": procs,
        "running": service_status == "running" or len(procs) > 0,
    }


def _query_ime_status(fg_hwnd: int) -> dict:
    if sys.platform != "win32":
        return {"layout_hex": None, "lang_id": None, "lang_tag": None, "open_status": None, "conversion_mode": None, "note": "non-Windows"}
    fg_tid = _user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    hkl = _user32.GetKeyboardLayout(fg_tid)
    hkl_int = int(hkl or 0) & 0xFFFFFFFFFFFFFFFF
    lang_id = hkl_int & 0xFFFF
    lang_tag = _LANG_TAG_MAP.get(lang_id, f"0x{lang_id:04x}")

    open_status = None
    conv_mode = None
    note = "ok"
    if fg_hwnd:
        ime_hwnd = _imm32.ImmGetDefaultIMEWnd(fg_hwnd)
        if ime_hwnd:
            res_open = ctypes.c_size_t(0)
            ok_open = _user32.SendMessageTimeoutW(
                ime_hwnd,
                _WM_IME_CONTROL,
                _IMC_GETOPENSTATUS,
                0,
                _SMTO_ABORTIFHUNG,
                IME_QUERY_TIMEOUT_MS,
                ctypes.byref(res_open),
            )
            if ok_open:
                open_status = bool(res_open.value)
            else:
                note = "ime_query_timeout_or_unavailable"

            res_conv = ctypes.c_size_t(0)
            ok_conv = _user32.SendMessageTimeoutW(
                ime_hwnd,
                _WM_IME_CONTROL,
                _IMC_GETCONVERSIONMODE,
                0,
                _SMTO_ABORTIFHUNG,
                IME_QUERY_TIMEOUT_MS,
                ctypes.byref(res_conv),
            )
            if ok_conv:
                conv_mode = int(res_conv.value)
        else:
            note = "no_default_ime_wnd"
    else:
        note = "no_foreground_window"

    return {
        "layout_hex": f"0x{hkl_int & 0xFFFFFFFF:08x}",
        "lang_id": f"0x{lang_id:04x}",
        "lang_tag": lang_tag,
        "open_status": open_status,
        "conversion_mode": conv_mode,
        "note": note,
    }


def _query_process_memory() -> dict:
    if sys.platform != "win32":
        return {"rss_mb": None, "vms_mb": None, "limit_mb": MEMORY_LIMIT_MB}
    pmc = _PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
    ok = _kernel32.K32GetProcessMemoryInfo(
        _kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb
    )
    if not ok:
        return {"rss_mb": None, "vms_mb": None, "limit_mb": MEMORY_LIMIT_MB}
    return {
        "rss_mb": round(pmc.WorkingSetSize / 1048576.0, 2),
        "vms_mb": round(pmc.PagefileUsage / 1048576.0, 2),
        "limit_mb": MEMORY_LIMIT_MB,
    }


def _draw_coord_grid(img: Image.Image) -> Image.Image:
    """在截图上纯绘制 0-1000 归一化坐标网格（主线 100、辅线 50 + 刻度标签），无检测模型。"""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = base.size
    font = ImageFont.load_default()

    # 辅网格线（每 50）
    for v in range(50, 1000, 100):
        x = round(v / 1000.0 * (w - 1))
        y = round(v / 1000.0 * (h - 1))
        draw.line([(x, 0), (x, h - 1)], fill=(0, 180, 255, 65), width=1)
        draw.line([(0, y), (w - 1, y)], fill=(0, 180, 255, 65), width=1)

    # 主网格线（每 100）+ 高对比度刻度底色标签
    for v in range(100, 1000, 100):
        x = round(v / 1000.0 * (w - 1))
        y = round(v / 1000.0 * (h - 1))
        draw.line([(x, 0), (x, h - 1)], fill=(255, 80, 40, 150), width=1)
        draw.line([(0, y), (w - 1, y)], fill=(255, 80, 40, 150), width=1)
        label = str(v)
        # 顶部 X 刻度
        draw.rectangle([x - 13, 2, x + 13, 16], fill=(0, 0, 0, 185))
        draw.text((x - 10, 3), label, fill=(255, 230, 80, 255), font=font)
        # 底部 X 刻度
        draw.rectangle([x - 13, h - 17, x + 13, h - 3], fill=(0, 0, 0, 185))
        draw.text((x - 10, h - 16), label, fill=(255, 230, 80, 255), font=font)
        # 左侧 Y 刻度
        draw.rectangle([2, y - 7, 28, y + 7], fill=(0, 0, 0, 185))
        draw.text((5, y - 6), label, fill=(255, 230, 80, 255), font=font)
        # 右侧 Y 刻度
        draw.rectangle([w - 29, y - 7, w - 3, y + 7], fill=(0, 0, 0, 185))
        draw.text((w - 26, y - 6), label, fill=(255, 230, 80, 255), font=font)

    # 角点标识
    draw.rectangle([2, 2, 16, 16], fill=(0, 0, 0, 185))
    draw.text((6, 3), "0", fill=(255, 230, 80, 255), font=font)
    draw.rectangle([w - 34, h - 17, w - 2, h - 3], fill=(0, 0, 0, 185))
    draw.text((w - 31, h - 16), "1000", fill=(255, 230, 80, 255), font=font)

    return Image.alpha_composite(base, overlay).convert("RGB")


def _validate_verify_spec(spec, default_region_px, sw: int, sh: int):
    """在执行动作前校验 verify 参数，返回规整化计划 dict。非法抛 ValueError。"""
    if spec is None:
        return None
    if not isinstance(spec, dict) or not spec:
        raise ValueError("verify 必须是非空对象")

    plan = {}
    wait_ms = spec.get("wait_ms", VERIFY_DEFAULT_WAIT_MS)
    if not isinstance(wait_ms, int) or isinstance(wait_ms, bool) or not (0 <= wait_ms <= VERIFY_MAX_WAIT_MS):
        raise ValueError(f"verify.wait_ms 必须是 0-{VERIFY_MAX_WAIT_MS} 的整数")
    plan["wait_ms"] = wait_ms

    if spec.get("diff"):
        if not isinstance(spec["diff"], bool):
            raise ValueError("verify.diff 必须是布尔值")
        if "region" in spec and spec["region"] is not None:
            region_px = _norm_rect_to_px(spec["region"], sw, sh)
        elif default_region_px is not None:
            rx0, ry0, rx1, ry1 = default_region_px
            region_px = [
                max(0, min(sw - 1, int(rx0))),
                max(0, min(sh - 1, int(ry0))),
                max(1, min(sw, int(rx1))),
                max(1, min(sh, int(ry1))),
            ]
            if region_px[2] <= region_px[0] or region_px[3] <= region_px[1]:
                raise ValueError("默认 verify region 无效，请显式传入 region")
        else:
            raise ValueError("verify.diff 需要 region（当前动作无默认目标区域）")

        ignore_raw = spec.get("ignore_regions", [])
        if not isinstance(ignore_raw, list) or len(ignore_raw) > DIFF_MAX_IGNORE_REGIONS:
            raise ValueError(f"verify.ignore_regions 必须是最多 {DIFF_MAX_IGNORE_REGIONS} 项的列表")
        ignore_px = [_norm_rect_to_px(ir, sw, sh) for ir in ignore_raw]

        threshold = spec.get("threshold", DIFF_DEFAULT_THRESHOLD)
        if not is_number(threshold) or not (0 < float(threshold) <= 1.0):
            raise ValueError("verify.threshold 必须是 (0, 1] 之间的数字")
        plan["diff"] = {
            "region_px": region_px,
            "region_norm": _rect_px_to_norm(region_px, sw, sh),
            "ignore_px": ignore_px,
            "threshold": float(threshold),
        }

    if "element_state" in spec and spec["element_state"] is not None:
        es = spec["element_state"]
        if not isinstance(es, dict):
            raise ValueError("verify.element_state 必须是对象")
        role = es.get("role")
        name = es.get("name")
        name_contains = es.get("name_contains")
        if role is not None and (not isinstance(role, str) or not role.strip()):
            raise ValueError("verify.element_state.role 必须是非空字符串")
        if name is not None and not isinstance(name, str):
            raise ValueError("verify.element_state.name 必须是字符串")
        if name_contains is not None and (not isinstance(name_contains, str) or not name_contains.strip()):
            raise ValueError("verify.element_state.name_contains 必须是非空字符串")
        if not (role or name is not None or name_contains):
            raise ValueError("verify.element_state 至少需提供 role、name 或 name_contains 之一")
        for bk in ("checked", "enabled", "exists"):
            if bk in es and es[bk] is not None and not isinstance(es[bk], bool):
                raise ValueError(f"verify.element_state.{bk} 必须是布尔值")
        max_depth = es.get("max_depth", UIA_DEFAULT_MAX_DEPTH)
        if not isinstance(max_depth, int) or isinstance(max_depth, bool) or not (1 <= max_depth <= UIA_MAX_DEPTH):
            raise ValueError(f"verify.element_state.max_depth 必须是 1-{UIA_MAX_DEPTH} 的整数")
        plan["element_state"] = {
            "window": es.get("window"),
            "role": role.strip().lower() if role else None,
            "name": name,
            "name_contains": name_contains.strip().lower() if name_contains else None,
            "checked": es.get("checked"),
            "enabled": es.get("enabled"),
            "exists": True if es.get("exists") is None else es["exists"],
            "max_depth": max_depth,
        }

    if "window_title_contains" in spec and spec["window_title_contains"] is not None:
        wtc = spec["window_title_contains"]
        if not isinstance(wtc, str) or not wtc.strip() or len(wtc) > MAX_TITLE_QUERY_LEN:
            raise ValueError("verify.window_title_contains 必须是非空字符串（上限 200 字符）")
        plan["window_title_contains"] = wtc.strip()

    if not ("diff" in plan or "element_state" in plan or "window_title_contains" in plan):
        raise ValueError("verify 至少需启用 diff、element_state 或 window_title_contains 之一")
    return plan


def _compute_region_diff(before_img: Image.Image, after_img: Image.Image, region_px, ignore_px_list, threshold: float) -> dict:
    """在内存计算 region 的 diff_ratio（>threshold 为有变化），支持缩放至最长边 ≤640 及 ignore_regions 掩膜。"""
    rx0, ry0, rx1, ry1 = region_px
    bw, bh = before_img.size
    if after_img.size != (bw, bh):
        after_img = after_img.resize((bw, bh), Image.Resampling.BILINEAR)

    longest = max(bw, bh)
    if longest > DIFF_MAX_SIDE:
        scale = DIFF_MAX_SIDE / float(longest)
        nw = max(1, round(bw * scale))
        nh = max(1, round(bh * scale))
        b_small = before_img.resize((nw, nh), Image.Resampling.BILINEAR)
        a_small = after_img.resize((nw, nh), Image.Resampling.BILINEAR)
    else:
        nw, nh = bw, bh
        b_small = before_img
        a_small = after_img

    sx = nw / float(bw)
    sy = nh / float(bh)
    diff_rgb = ImageChops.difference(b_small, a_small)
    r, g, b = diff_rgb.split()
    max_diff = ImageChops.lighter(ImageChops.lighter(r, g), b)

    mask = Image.new("L", (nw, nh), 255)
    if ignore_px_list:
        mdraw = ImageDraw.Draw(mask)
        for ix0, iy0, ix1, iy1 in ignore_px_list:
            lx0 = max(0, min(nw, math.floor((ix0 - rx0) * sx)))
            ly0 = max(0, min(nh, math.floor((iy0 - ry0) * sy)))
            lx1 = max(0, min(nw, math.ceil((ix1 - rx0) * sx)))
            ly1 = max(0, min(nh, math.ceil((iy1 - ry0) * sy)))
            if lx1 > lx0 and ly1 > ly0:
                mdraw.rectangle([lx0, ly0, lx1 - 1, ly1 - 1], fill=0)

    mask_hist = mask.histogram()
    considered = int(mask_hist[255])
    if considered <= 0:
        return {
            "ok": False,
            "diff_ratio": 0.0,
            "mae": 0.0,
            "threshold": threshold,
            "changed_pixels": 0,
            "considered_pixels": 0,
            "calc_size": [nw, nh],
            "region_norm": _rect_px_to_norm(region_px, *_get_screen_size()),
            "region_px": region_px,
            "reason": "all_pixels_ignored",
        }

    # 用 mask 清零 ignore_regions 内的差异，并用 histogram 统计超阈值像素（纯 C 层极快）
    masked = ImageChops.multiply(max_diff, mask)
    hist = masked.histogram()
    changed = sum(hist[DIFF_PIXEL_DELTA + 1:])
    mae = sum(i * c for i, c in enumerate(hist)) / float(considered)
    diff_ratio = changed / float(considered)
    return {
        "ok": diff_ratio > threshold,
        "diff_ratio": round(diff_ratio, 6),
        "mae": round(mae, 3),
        "threshold": threshold,
        "changed_pixels": int(changed),
        "considered_pixels": considered,
        "calc_size": [nw, nh],
        "region_norm": _rect_px_to_norm(region_px, *_get_screen_size()),
        "region_px": region_px,
    }


def _evaluate_post_verify(plan: dict, before_img, sw: int, sh: int) -> dict:
    """在动作执行完后运行各项验证（验证帧仅在内存）。"""
    out = {"ok": True}
    if "diff" in plan:
        dspec = plan["diff"]
        try:
            after_img = ImageGrab.grab(bbox=tuple(dspec["region_px"])).convert("RGB")
            dres = _compute_region_diff(
                before_img, after_img, dspec["region_px"], dspec["ignore_px"], dspec["threshold"]
            )
            del after_img
        except OSError as e:
            dres = {"ok": False, "reason": f"capture_failed: {e}"}
        out["diff"] = dres
        if not dres["ok"]:
            out["ok"] = False

    if "window_title_contains" in plan:
        needle = plan["window_title_contains"]
        fg = int(_user32.GetForegroundWindow() or 0) if sys.platform == "win32" else 0
        title = _get_window_title(fg)
        ok_t = needle.lower() in title.lower()
        out["window_title_contains"] = {
            "ok": ok_t,
            "expected": needle,
            "actual_title": title,
            "foreground_handle": fg,
        }
        if not ok_t:
            out["ok"] = False

    if "element_state" in plan:
        es = plan["element_state"]
        try:
            win_info, win_err = _resolve_target_window(es.get("window"))
        except ValueError as e:
            win_info, win_err = None, str(e)
        if win_info is None:
            out["element_state"] = {"ok": False, "reason": "window_not_found", "detail": win_err}
            out["ok"] = False
        else:
            qres = UIA_WORKER.query_elements(
                hwnd=win_info["handle"],
                sw=sw,
                sh=sh,
                role=es.get("role"),
                name_contains=es.get("name_contains") or (es.get("name") if es.get("name") else None),
                max_depth=es["max_depth"],
                limit=UIA_DEFAULT_LIMIT,
                timeout_s=2.0,
            )
            matches = qres.get("elements", [])
            if es.get("name") is not None:
                matches = [m for m in matches if m.get("name") == es["name"]]
            if not es["exists"]:
                ok_e = (len(matches) == 0) and qres.get("error") != "uia_timeout"
                out["element_state"] = {
                    "ok": ok_e,
                    "exists_expected": False,
                    "matched_count": len(matches),
                    "uia_error": qres.get("error"),
                }
            else:
                if not matches:
                    out["element_state"] = {
                        "ok": False,
                        "reason": qres.get("error") or "element_not_found",
                        "matched_count": 0,
                        "truncated": qres.get("truncated", False),
                    }
                else:
                    matched_ok = []
                    for m in matches:
                        ck_ok = True if es.get("checked") is None else (m.get("checked") == es["checked"])
                        en_ok = True if es.get("enabled") is None else (m.get("enabled") == es["enabled"])
                        if ck_ok and en_ok:
                            matched_ok.append(m)
                    sample = matches[0]
                    out["element_state"] = {
                        "ok": len(matched_ok) > 0,
                        "matched_count": len(matches),
                        "state_matched_count": len(matched_ok),
                        "actual_sample": {
                            "role": sample.get("role"),
                            "name": sample.get("name"),
                            "enabled": sample.get("enabled"),
                            "checked": sample.get("checked"),
                        },
                    }
            if not out["element_state"]["ok"]:
                out["ok"] = False

    return out


def _default_region_for_point(px: int, py: int, sw: int, sh: int, pad: int = DIFF_DEFAULT_PAD_PX):
    return [
        max(0, px - pad),
        max(0, py - pad),
        min(sw, px + pad),
        min(sh, py + pad),
    ]


def _default_region_for_fg(sw: int, sh: int):
    if sys.platform != "win32":
        return None
    fg = int(_user32.GetForegroundWindow() or 0)
    if not fg:
        return None
    r = _get_window_rect_px(fg, bool(_user32.IsIconic(fg)))
    if r[2] <= r[0] or r[3] <= r[1]:
        return None
    return [max(0, r[0]), max(0, r[1]), min(sw, r[2]), min(sh, r[3])]


@app.errorhandler(pyautogui.FailSafeException)
def failsafe(_e):
    return api_error("failsafe", "紧急中止已触发（鼠标在屏幕角落）", 409)


@app.errorhandler(413)
def payload_too_large(_e):
    return api_error("file_too_large", "请求体超过上限（单文件上限 20MB）", 413)


def _json_no_disposition(payload: dict, status: int = 200):
    resp = make_response(jsonify(payload), status)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers.pop("Content-Disposition", None)
    return resp


_todesk_probe_cache = {"mtime": None, "data": None}


def _query_dpi_awareness() -> bool:
    """实时探测当前线程 DPI 感知状态（0=UNAWARE, 1=SYSTEM_AWARE, 2=PER_MONITOR_AWARE）。"""
    if sys.platform != "win32":
        return False
    try:
        ctx = _user32.GetThreadDpiAwarenessContext()
        awareness = int(_user32.GetAwarenessFromDpiAwarenessContext(ctx))
        return awareness in (1, 2)
    except Exception:
        try:
            _user32.IsProcessDPIAware.restype = wintypes.BOOL
            return bool(_user32.IsProcessDPIAware())
        except Exception:
            return False


def _load_last_todesk_probe():
    """按文件 mtime 内存缓存 todesk_probe.json（仅通道状态，不含输入明文）。"""
    try:
        st = os.stat(TODESK_PROBE_PATH)
    except OSError:
        _todesk_probe_cache["mtime"] = None
        _todesk_probe_cache["data"] = None
        return None
    if _todesk_probe_cache["mtime"] == st.st_mtime:
        return _todesk_probe_cache["data"]
    try:
        with open(TODESK_PROBE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        _todesk_probe_cache["mtime"] = st.st_mtime
        _todesk_probe_cache["data"] = data
        return data
    except Exception:
        return _todesk_probe_cache["data"]


def _display_rect_to_norm(rect_px, primary_rect_px):
    """按主屏物理尺寸映射显示器矩形至归一化坐标（主屏恒为 [0,0,1000,1000]；副屏保留相对位置）。"""
    px0, py0, px1, py1 = primary_rect_px
    pw = max(1, px1 - px0)
    ph = max(1, py1 - py0)
    l, t, r, b = rect_px
    return [
        round((l - px0) / pw * 1000),
        round((t - py0) / ph * 1000),
        round((r - px0) / pw * 1000),
        round((b - py0) / ph * 1000),
    ]


def _enumerate_displays() -> list:
    """枚举物理显示器及其 DPI 缩放比（不改系统注册表）。"""
    if sys.platform != "win32":
        return []
    raw_items = []
    sys_dpi = 96
    try:
        val = int(_user32.GetDpiForSystem() or 96)
        if val > 0:
            sys_dpi = val
    except Exception:
        pass

    def _cb(hmon, _hdc, _lprect, _lparam):
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return True
        r = mi.rcMonitor
        rect_px = [int(r.left), int(r.top), int(r.right), int(r.bottom)]
        primary = bool(mi.dwFlags & _MONITORINFOF_PRIMARY)
        dpi_x = sys_dpi
        if _shcore is not None:
            dx = wintypes.UINT(0)
            dy = wintypes.UINT(0)
            hr = _shcore.GetDpiForMonitor(hmon, _MDT_EFFECTIVE_DPI, ctypes.byref(dx), ctypes.byref(dy))
            if hr == 0 and dx.value > 0:
                dpi_x = int(dx.value)
        raw_items.append({
            "handle": int(hmon),
            "rect_px": rect_px,
            "dpi_scale": round(dpi_x / 96.0, 4),
            "primary": primary,
        })
        return True

    cb = _MonitorEnumProc(_cb)
    ok = _user32.EnumDisplayMonitors(None, None, cb, 0)
    if not ok or not raw_items:
        raise RuntimeError("EnumDisplayMonitors failed or returned empty")

    raw_items.sort(key=lambda d: (not d["primary"], d["rect_px"][0], d["rect_px"][1]))
    primary_item = next((d for d in raw_items if d["primary"]), raw_items[0])
    p_rect = primary_item["rect_px"]

    displays = []
    for idx, item in enumerate(raw_items, start=1):
        displays.append({
            "id": idx,
            "handle": item["handle"],
            "rect_px": item["rect_px"],
            "rect_norm": _display_rect_to_norm(item["rect_px"], p_rect),
            "dpi_scale": item["dpi_scale"],
            "primary": item["primary"],
        })
    return displays


@app.get("/health")
def health():
    """独立无锁健康检查，不依赖 UIA、不调 COM、不触发截图。"""
    sw, sh = _get_screen_size()
    fg_hwnd = int(_user32.GetForegroundWindow() or 0) if sys.platform == "win32" else 0
    fg_info = _build_window_info(fg_hwnd, fg_hwnd, sw, sh) if fg_hwnd else None
    todesk = _query_todesk_status()
    ime = _query_ime_status(fg_hwnd)
    mem = _query_process_memory()
    displays_count = int(_user32.GetSystemMetrics(_SM_CMONITORS) or 1) if sys.platform == "win32" else 1
    return jsonify(
        ok=True,
        screen=[sw, sh],
        version=VERSION,
        phase=PHASE,
        host=BOUND_HOST,
        port=BOUND_PORT,
        boot_id=_RUNTIME_STATE["boot_id"],
        started_at=_RUNTIME_STATE["started_at"],
        uptime_s=round(time.monotonic() - START_MONOTONIC, 2),
        unclean_restart=_RUNTIME_STATE["unclean_restart"],
        ephemeral_state_reset=_RUNTIME_STATE["ephemeral_state_reset"],
        dpi_aware=_query_dpi_awareness(),
        displays_count=displays_count,
        foreground_window=fg_info,
        todesk=todesk,
        todesk_running=todesk["running"],
        todesk_service_running=(todesk["service_status"] == "running"),
        last_todesk_probe=_load_last_todesk_probe(),
        ime=ime,
        uia=UIA_WORKER.status_snapshot(),
        optional_components=_COMPONENT_STATUS["optional_components"],
        memory=mem,
        p1a={
            "transfer_dir_ready": TRANSFER_MGR.is_ready(),
            "pending_confirms": CONFIRM_STORE.pending_count(),
            "clipboard_sta_alive": CLIPBOARD_MGR.alive,
            "batch_cache_size": len(_batch_cache),
        },
        p1b={
            "som_enabled": True,
            "shot_mark_cache_size": SHOT_MARK_STORE.size(),
            "shot_ttl_s": SHOT_TTL_S,
        },
        p2b={
            "clipboard_formats_enabled": True,
            "paste_enabled": True,
            "snapshot_count": CLIPBOARD_MGR.snapshot_count(),
            "cf_png_id": CF_PNG,
            "cf_html_id": CF_HTML,
        },
        p2c={
            "probe_enabled": True,
            "invoke_enabled": True,
            "set_value_enabled": True,
            "snapshot_count": UIA_SNAPSHOT_STORE.size(),
            "snapshot_ttl_ms": UIA_SNAPSHOT_TTL_MS,
            "probe_count": UIA_WORKER.probe_count,
            "hung_isolated_count": UIA_WORKER.hung_isolated_count,
            "invoke_count": UIA_WORKER.invoke_count,
            "set_value_count": UIA_WORKER.set_value_count,
            "password_blocked_count": UIA_WORKER.password_blocked_count,
            "noop_detected_count": UIA_WORKER.noop_detected_count,
        },
        p2d={
            "batch_dedup_max": BATCH_DEDUP_MAX,
            "batch_dedup_ttl_s": int(BATCH_DEDUP_TTL_S),
            "batch_cache_size": len(_batch_cache),
            "batch_max_steps": BATCH_MAX_STEPS,
            "scroll_anchor_verify_enabled": True,
            "modal_intercept_count": _P2D_STATS["modal_intercepted"],
            "conflict_count": _P2D_STATS["request_id_conflict"],
            "replay_count": _P2D_STATS["idempotent_replay"],
            "scroll_invalidations": _P2D_STATS["scroll_invalidations"],
        },
        p2e={
            "drag_enabled": True,
            "context_menu_enabled": True,
            "hover_enabled": True,
            "drag_count": _P2E_STATS["drag_count"],
            "drag_restricted_blocked": _P2E_STATS["drag_restricted_blocked"],
            "drag_confirm_blocked": _P2E_STATS["drag_confirm_blocked"],
            "drag_interrupted_count": _P2E_STATS["drag_interrupted_count"],
            "drag_stuck_key_count": _P2E_STATS["drag_stuck_key_count"],
            "context_menu_count": _P2E_STATS["context_menu_count"],
            "context_menu_win32_count": _P2E_STATS["context_menu_win32_count"],
            "context_menu_diff_count": _P2E_STATS["context_menu_diff_count"],
            "hover_count": _P2E_STATS["hover_count"],
            "release_hook_calls": _P2E_STATS["release_hook_calls"],
        },
        p2f={
            "diag_route_enabled": True,
            "app_profiles_version": _load_app_profiles_meta()[0],
        },
    )


@app.get("/displays")
def displays():
    """枚举显示器与 DPI 缩放比（无锁独立查询，不改系统注册表）。"""
    if sys.platform != "win32":
        return api_error("display_query_failed", "仅支持 Windows", 501)
    try:
        items = _enumerate_displays()
    except Exception as e:
        log("displays display_query_failed")
        return api_error("display_query_failed", f"枚举显示器失败: {e}", 500)
    log(f"displays count={len(items)}")
    return jsonify(ok=True, displays=items)


@app.get("/windows")
def windows():
    """枚举可见顶层窗口（双字段 rect_norm / rect_px）。"""
    if sys.platform != "win32":
        return api_error("not_supported", "仅支持 Windows", 501)
    wins = _enumerate_windows()
    log(f"windows count={len(wins)}")
    return jsonify(ok=True, windows=wins)


@app.post("/activate_window")
def activate_window():
    """激活指定窗口并轮询验证前台（上限 2 秒）；失败返回 foreground_required。"""
    if sys.platform != "win32":
        return api_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return api_error("bad_params", "JSON 必须是对象", 400)
    has_handle = "handle" in d and d["handle"] is not None
    has_title = "title_contains" in d and d["title_contains"] is not None
    if has_handle == has_title:
        return api_error("bad_params", "必须且只能提供 handle 或 title_contains 之一", 400)

    target_hwnd = 0
    if has_handle:
        h = d["handle"]
        if not isinstance(h, int) or isinstance(h, bool) or h <= 0:
            return api_error("bad_params", "handle 必须是正整数", 400)
        if not _user32.IsWindow(h):
            return api_error("window_not_found", f"窗口句柄不存在: {h}", 404)
        target_hwnd = h
    else:
        needle = d["title_contains"]
        if not isinstance(needle, str) or not needle.strip() or len(needle) > MAX_TITLE_QUERY_LEN:
            return api_error("bad_params", "title_contains 必须是非空字符串（上限 200 字符）", 400)
        needle_l = needle.strip().lower()
        wins = _enumerate_windows()
        matches = [w for w in wins if needle_l in w["title"].lower()]
        if not matches:
            return api_error("window_not_found", "未找到匹配标题的可见窗口", 404)
        matches.sort(key=lambda w: (w["minimized"], not w["foreground"]))
        target_hwnd = matches[0]["handle"]

    sw, sh = _get_screen_size()
    with action_slot() as got:
        if not got:
            return api_error("busy", "上一个操作还没完成", 409)
        ok, cur_fg = _activate_window_win32(target_hwnd, ACTIVATE_TIMEOUT_S)

    win_info = _build_window_info(target_hwnd, cur_fg, sw, sh)
    if not ok:
        log(f"activate_window failed handle={target_hwnd} fg={cur_fg}")
        return api_error(
            "foreground_required",
            "无法在 2 秒内将目标窗口置于前台",
            409,
            window=win_info,
            foreground_handle=cur_fg,
        )
    log(f"activate_window ok handle={target_hwnd}")
    return jsonify(ok=True, window=win_info)


@app.get("/elements")
def elements():
    """UIA 无障碍树查询（独立子进程 worker，不强发 Chromium 激活信号）。"""
    if sys.platform != "win32":
        return api_error("not_supported", "仅支持 Windows", 501)

    window_param = request.args.get("window", None)
    role_param = request.args.get("role", None)
    name_param = request.args.get("name_contains", None)
    if role_param is not None:
        role_param = role_param.strip().lower()
        if not role_param or len(role_param) > 40:
            return api_error("bad_params", "role 必须是非空字符串（上限 40 字符）", 400)
    if name_param is not None:
        if len(name_param) > MAX_TITLE_QUERY_LEN:
            return api_error("bad_params", "name_contains 长度超过 200 字符", 400)
        name_param = name_param.strip() or None

    try:
        max_depth = _parse_int_param("max_depth", UIA_DEFAULT_MAX_DEPTH, 1, UIA_MAX_DEPTH)
        limit = _parse_int_param("limit", UIA_DEFAULT_LIMIT, 1, UIA_MAX_LIMIT)
        timeout_s = _parse_float_param("timeout", default=UIA_DEFAULT_TIMEOUT_S)
    except ValueError as e:
        return api_error("bad_params", str(e), 400)
    if not (UIA_MIN_TIMEOUT_S <= timeout_s <= UIA_MAX_TIMEOUT_S):
        return api_error("bad_params", f"timeout 必须在 {UIA_MIN_TIMEOUT_S}-{UIA_MAX_TIMEOUT_S} 秒之间", 400)

    try:
        win_info, win_err = _resolve_target_window(window_param)
    except ValueError as e:
        return api_error("bad_params", str(e), 400)
    if win_info is None:
        return api_error("window_not_found", win_err, 404)

    sw, sh = _get_screen_size()
    t0 = time.monotonic()
    res = UIA_WORKER.query_elements(
        hwnd=win_info["handle"],
        sw=sw,
        sh=sh,
        role=role_param,
        name_contains=name_param,
        max_depth=max_depth,
        limit=limit,
        timeout_s=timeout_s,
        prefer_focused=True,
    )
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    if res["ok"]:
        snap_id, snap_ttl_ms, pub_elements = UIA_SNAPSHOT_STORE.create(win_info["handle"], res["elements"], max_depth)
        log(f"elements ok count={len(pub_elements)} trunc={res['truncated']} depth={max_depth} ms={elapsed_ms}")
        return jsonify(
            ok=True,
            window=win_info,
            elements=pub_elements,
            truncated=res["truncated"],
            snapshot_id=snap_id,
            snapshot_ttl_ms=snap_ttl_ms,
            scroll_epoch=UIA_SNAPSHOT_STORE.get_scroll_epoch(win_info["handle"]),
        )
    err_code = res.get("error", "uia_worker_error")
    status_code = 503 if err_code in ("uia_worker_error", "uia_unavailable") else 200
    partial_clean = [{k: v for k, v in el.items() if k != "_runtime_id_hash"} for el in res.get("elements", [])]
    log(f"elements {err_code} count={len(partial_clean)} trunc={res.get('truncated', False)} ms={elapsed_ms}")
    return jsonify(
        ok=False,
        error=err_code,
        detail=res.get("detail", ""),
        window=win_info,
        elements=partial_clean,
        truncated=bool(res.get("truncated", False)),
    ), status_code


@app.get("/shot")
def shot():
    grid_raw = request.args.get("grid", None)
    marks_raw = request.args.get("marks", None)
    use_grid = False
    use_marks = False
    if grid_raw is not None:
        g = grid_raw.strip().lower()
        if g in ("1", "true"):
            use_grid = True
        elif g in ("0", "false", ""):
            use_grid = False
        else:
            return api_error("bad_params", "grid 仅支持 0 或 1", 400)
    if marks_raw is not None:
        mk = marks_raw.strip().lower()
        if mk in ("1", "true"):
            use_marks = True
        elif mk in ("0", "false", ""):
            use_marks = False
        else:
            return api_error("bad_params", "marks 仅支持 0 或 1", 400)
    if use_grid and use_marks:
        return api_error("bad_params", "marks 与 grid 不能同时启用", 400)

    if use_marks:
        return _shot_with_marks()

    try:
        img = ImageGrab.grab().convert("RGB")
    except OSError as e:
        return jsonify(ok=False, error=f"截屏失败（可能处于锁屏状态）: {e}"), 503
    w, h = img.size
    scale = 1.0
    if w > MAX_SHOT_WIDTH:
        scale = min(scale, MAX_SHOT_WIDTH / w)
    longest = max(w, h)
    if longest > MAX_SHOT_LONG_EDGE:
        scale = min(scale, MAX_SHOT_LONG_EDGE / longest)
    if scale < 1.0:
        img = img.resize(
            (max(1, round(w * scale)), max(1, round(h * scale))),
            Image.Resampling.LANCZOS,
        )
    if use_grid:
        img = _draw_coord_grid(img)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82 if use_grid else 80)
    buf.seek(0)
    log("shot grid=1" if use_grid else "shot")
    return send_file(buf, mimetype="image/jpeg")


def _shot_with_marks():
    """基于 UIA /elements 的 SoM 编号标注截图；空树返 marks_unavailable，绝不用 OCR 伪造。"""
    if sys.platform != "win32":
        return api_error("not_supported", "仅支持 Windows", 501)
    window_param = request.args.get("window", None)
    role_param = request.args.get("role", None)
    name_param = request.args.get("name_contains", None)
    if role_param is not None:
        role_param = role_param.strip().lower()
        if not role_param or len(role_param) > 40:
            return api_error("bad_params", "role 必须是非空字符串（上限 40 字符）", 400)
    if name_param is not None:
        if len(name_param) > MAX_TITLE_QUERY_LEN:
            return api_error("bad_params", "name_contains 长度超过 200 字符", 400)
        name_param = name_param.strip() or None
    try:
        max_depth = _parse_int_param("max_depth", UIA_DEFAULT_MAX_DEPTH, 1, UIA_MAX_DEPTH)
        limit = _parse_int_param("limit", UIA_DEFAULT_LIMIT, 1, UIA_MAX_LIMIT)
        timeout_s = _parse_float_param("timeout", default=UIA_DEFAULT_TIMEOUT_S)
    except ValueError as e:
        return api_error("bad_params", str(e), 400)
    if not (UIA_MIN_TIMEOUT_S <= timeout_s <= UIA_MAX_TIMEOUT_S):
        return api_error("bad_params", f"timeout 必须在 {UIA_MIN_TIMEOUT_S}-{UIA_MAX_TIMEOUT_S} 秒之间", 400)
    try:
        win_info, win_err = _resolve_target_window(window_param)
    except ValueError as e:
        return api_error("bad_params", str(e), 400)
    if win_info is None:
        return api_error("window_not_found", win_err, 404)

    sw, sh = _get_screen_size()
    res = UIA_WORKER.query_elements(
        hwnd=win_info["handle"],
        sw=sw,
        sh=sh,
        role=role_param,
        name_contains=name_param,
        max_depth=max_depth,
        limit=limit,
        timeout_s=timeout_s,
        prefer_focused=True,
    )
    elements = res.get("elements", [])
    if not res.get("ok") or not elements:
        uia_err = res.get("error") or "uia_empty"
        log(f"shot marks_unavailable uia_error={uia_err}")
        return jsonify(
            ok=False,
            error="marks_unavailable",
            detail=f"UIA 无障碍树不可用或为空（{uia_err}），不伪造编号；请降级使用 GET /shot?grid=1 与 GET /crop",
            uia_error=uia_err,
            fallback=["GET /shot?grid=1", "GET /crop"],
            window=win_info,
            marks=[],
            truncated=bool(res.get("truncated", False)),
        ), 200

    try:
        clean_img = ImageGrab.grab().convert("RGB")
    except OSError as e:
        return api_error("capture_failed", f"截屏失败（可能处于锁屏状态）: {e}", 503)

    # 先基于干净原图计算各目标 bbox 感知哈希，再在副本上绘制框外编号（帧不入缓存不落盘）
    shot_meta = SHOT_MARK_STORE.create(win_info["handle"], [sw, sh], clean_img, elements)
    annotated = render_som_image(clean_img, shot_meta["render_marks"], MAX_SHOT_WIDTH, MAX_SHOT_LONG_EDGE)
    del clean_img
    buf = io.BytesIO()
    annotated.save(buf, "JPEG", quality=82)
    img_size = list(annotated.size)
    del annotated
    image_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    log(f"shot marks=1 count={len(shot_meta['marks'])} trunc={res.get('truncated', False)}")
    return jsonify(
        ok=True,
        shot_id=shot_meta["shot_id"],
        created_at=shot_meta["created_at"],
        expires_at=shot_meta["expires_at"],
        ttl_s=shot_meta["ttl_s"],
        mime="image/jpeg",
        image_b64=image_b64,
        image_size_px=img_size,
        screen_px=[sw, sh],
        window=win_info,
        truncated=bool(res.get("truncated", False)),
        marks=shot_meta["marks"],
    )


@app.post("/click_mark")
def click_mark():
    """按 shot_id + mark 编号点击；校验时效、前台 hwnd 及目标区域感知哈希防过期误点。"""
    if sys.platform != "win32":
        return api_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return api_error("bad_params", "JSON 必须是对象", 400)
    extra = set(d.keys()) - {"shot_id", "mark", "button", "double", "verify"}
    if extra:
        return api_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)

    shot_id = d.get("shot_id")
    if not isinstance(shot_id, str) or not shot_id.strip() or len(shot_id) > 64:
        return api_error("bad_params", "shot_id 必填且为非空字符串", 400)
    shot_id = shot_id.strip()
    mark_id = d.get("mark")
    if not isinstance(mark_id, int) or isinstance(mark_id, bool) or mark_id <= 0:
        return api_error("bad_params", "mark 必须是正整数编号", 400)
    button = d.get("button", "left")
    if button not in ("left", "right", "middle"):
        return api_error("bad_params", "button 不合法", 400)
    double = d.get("double", False)
    if not isinstance(double, bool):
        return api_error("bad_params", "double 必须是布尔值", 400)

    ent, mark, lerr = SHOT_MARK_STORE.lookup(shot_id, mark_id)
    if lerr:
        log(f"click_mark rejected {lerr[0]}")
        return api_error(lerr[0], lerr[1], lerr[2])

    target_hwnd = ent["hwnd"]
    if not _user32.IsWindow(target_hwnd):
        return api_error("shot_expired", "shot_id 绑定窗口已关闭，请重拍", 409, shot_id=shot_id, mark=mark_id)
    cur_fg = int(_user32.GetForegroundWindow() or 0)
    if cur_fg != target_hwnd:
        log("click_mark foreground_lost")
        return api_error(
            "foreground_lost",
            "当前前台窗口与 shot_id 绑定窗口不一致，请激活原窗口或重拍",
            409,
            shot_id=shot_id,
            mark=mark_id,
            expected_hwnd=target_hwnd,
            actual_hwnd=cur_fg,
        )

    # 重算目标 bbox 区域感知哈希（仅该目标区域，无关变化不误杀）
    hb = mark["hash_bbox_px"]
    try:
        patch = ImageGrab.grab(bbox=tuple(hb)).convert("RGB")
        cur_sig = compute_region_signature(patch)
        del patch
    except OSError as e:
        return api_error("capture_failed", f"哈希校验截屏失败: {e}", 503)

    changed, hamming, rgb_drift = compare_region_signatures((mark["dhash"], mark["avg_rgb"]), cur_sig)
    if changed:
        log(f"click_mark shot_expired mark={mark_id} hamming={hamming} drift={rgb_drift:.1f}")
        return api_error(
            "shot_expired",
            "目标区域画面已变化，请重新调用 GET /shot?marks=1 拍摄",
            409,
            shot_id=shot_id,
            mark=mark_id,
            hamming_distance=hamming,
            rgb_drift=round(rgb_drift, 1),
        )

    px, py = to_pixel(mark["x"], mark["y"])
    clicks = 2 if double else 1
    sw, sh = _get_screen_size()
    rx0, ry0, rx1, ry1 = mark["rect_px"]
    default_region = [max(0, rx0 - 80), max(0, ry0 - 80), min(sw, rx1 + 80), min(sh, ry1 + 80)]
    return _run_action_with_verify(
        lambda: (pyautogui.click(px, py, clicks=clicks, button=button) and None),
        d.get("verify"),
        default_region,
        f"click_mark mark={mark_id} hamming={hamming}",
    )


@app.get("/crop")
def crop():
    """局部裁剪放大（纯内存），返回 JSON（JPEG base64 + 精确坐标映射）。"""
    try:
        nx = _parse_float_param("x", required=True)
        ny = _parse_float_param("y", required=True)
        nw = _parse_float_param("w", default=DEFAULT_CROP_W)
        nh = _parse_float_param("h", default=DEFAULT_CROP_H)
        req_scale = _parse_float_param("scale", default=DEFAULT_CROP_SCALE)
    except ValueError as e:
        return api_error("bad_params", str(e), 400)

    if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
        return api_error("bad_params", "x 和 y 必须在 0-1000 之间", 400)
    if not (1 <= nw <= 1000 and 1 <= nh <= 1000):
        return api_error("bad_params", "w 和 h 必须在 1-1000 之间", 400)
    if not (MIN_CROP_SCALE <= req_scale <= MAX_CROP_SCALE):
        return api_error("bad_params", "scale 必须在 0.5-4 之间", 400)

    sw, sh = _get_screen_size()
    cx_px = nx / 1000.0 * (sw - 1)
    cy_px = ny / 1000.0 * (sh - 1)
    cw_px = max(1, round(nw / 1000.0 * sw))
    ch_px = max(1, round(nh / 1000.0 * sh))

    raw_x0 = round(cx_px - cw_px / 2.0)
    raw_y0 = round(cy_px - ch_px / 2.0)
    raw_x1 = raw_x0 + cw_px
    raw_y1 = raw_y0 + ch_px

    x0 = max(0, min(sw - 1, raw_x0))
    y0 = max(0, min(sh - 1, raw_y0))
    x1 = max(x0 + 1, min(sw, raw_x1))
    y1 = max(y0 + 1, min(sh, raw_y1))
    clamped = (x0 != raw_x0) or (y0 != raw_y0) or (x1 != raw_x1) or (y1 != raw_y1)

    try:
        img = ImageGrab.grab(bbox=(x0, y0, x1, y1)).convert("RGB")
    except OSError as e:
        return api_error("capture_failed", f"裁剪截屏失败（可能处于锁屏状态）: {e}", 503)

    crop_w, crop_h = img.size
    desired_w = max(1, round(crop_w * req_scale))
    desired_h = max(1, round(crop_h * req_scale))
    scale_capped = False
    if max(desired_w, desired_h) > MAX_CROP_SIDE:
        fit = MAX_CROP_SIDE / max(desired_w, desired_h)
        out_w = max(1, round(desired_w * fit))
        out_h = max(1, round(desired_h * fit))
        scale_capped = True
    else:
        out_w, out_h = desired_w, desired_h

    if (out_w, out_h) != (crop_w, crop_h):
        img = img.resize((out_w, out_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    image_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    scale_x = round(out_w / crop_w, 6)
    scale_y = round(out_h / crop_h, 6)
    rect_px = [x0, y0, x0 + crop_w, y0 + crop_h]
    rect_norm = _rect_px_to_norm(rect_px, sw, sh)
    log(f"crop out={out_w}x{out_h} clamped={clamped} capped={scale_capped}")
    return jsonify(
        ok=True,
        mime="image/jpeg",
        image_b64=image_b64,
        unit="norm_0_1000",
        rect_norm=rect_norm,
        rect_px=rect_px,
        requested_rect_px=[raw_x0, raw_y0, raw_x1, raw_y1],
        clamped=clamped,
        offset_px=[x0, y0],
        offset_norm=[rect_norm[0], rect_norm[1]],
        size_px=[crop_w, crop_h],
        output_size_px=[out_w, out_h],
        screen_px=[sw, sh],
        requested_scale=req_scale,
        scale=round((scale_x + scale_y) / 2.0, 6),
        scale_x=scale_x,
        scale_y=scale_y,
        scale_capped=scale_capped,
        formula=(
            "screen_px_x = offset_px[0] + crop_x / scale_x; "
            "screen_px_y = offset_px[1] + crop_y / scale_y; "
            "norm_x = screen_px_x / (screen_px[0] - 1) * 1000; "
            "norm_y = screen_px_y / (screen_px[1] - 1) * 1000"
        ),
    )


def _run_action_with_verify(action_fn, verify_spec, default_region_px, log_label: str):
    """统一执行动作并可选附加局部 verify；verify 失败返回 ok:false, error:'verify_failed'。"""
    sw, sh = _get_screen_size()
    try:
        plan = _validate_verify_spec(verify_spec, default_region_px, sw, sh)
    except ValueError as e:
        return api_error("bad_params", str(e), 400)

    before_img = None
    with action_slot() as got:
        if not got:
            return jsonify(ok=False, error="上一个操作还没完成"), 409
        if plan and "diff" in plan:
            try:
                before_img = ImageGrab.grab(bbox=tuple(plan["diff"]["region_px"])).convert("RGB")
            except OSError as e:
                return api_error("capture_failed", f"verify 截屏失败: {e}", 503)
        err_resp = action_fn()
        if err_resp is not None:
            if before_img is not None:
                del before_img
            return err_resp
        if plan and plan["wait_ms"] > 0:
            time.sleep(plan["wait_ms"] / 1000.0)

    if plan is None:
        log(log_label)
        return jsonify(ok=True)

    vres = _evaluate_post_verify(plan, before_img, sw, sh)
    if before_img is not None:
        del before_img
    if not vres["ok"]:
        log(f"{log_label} verify_failed")
        return jsonify(
            ok=False,
            error="verify_failed",
            detail="动作已执行，但局部 verify 未通过",
            action_executed=True,
            verify=vres,
        )
    log(f"{log_label} verify_ok")
    return jsonify(ok=True, verify=vres)


@app.post("/click")
def click():
    d = get_json_dict()
    if d is None:
        return jsonify(ok=False, error="JSON 必须是对象"), 400
    try:
        x, y = to_pixel(d.get("x"), d.get("y"))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    button = d.get("button", "left")
    if button not in ("left", "right", "middle"):
        return jsonify(ok=False, error="button 不合法"), 400
    double = d.get("double", False)
    if not isinstance(double, bool):
        return jsonify(ok=False, error="double 必须是布尔值"), 400
    clicks = 2 if double else 1
    sw, sh = _get_screen_size()
    default_region = _default_region_for_point(x, y, sw, sh)
    return _run_action_with_verify(
        lambda: (pyautogui.click(x, y, clicks=clicks, button=button) and None),
        d.get("verify"),
        default_region,
        f"click {button} x{clicks} at ({d.get('x')},{d.get('y')})",
    )


# ---------------------------------------------------------------------------
# P2d 复用模块：局部锚点内存像素 diff、Win32 原生模态检测、异常键鼠释放钩子
# ---------------------------------------------------------------------------

_GW_OWNER = 4
_INPUT_MOUSE = 0
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_GUI_INMENUMODE = 0x0004
_GUI_POPUPMENUMODE = 0x0010
_RELEASE_VKS = (
    0xA2, 0xA3, 0x11,  # LCtrl / RCtrl / Ctrl
    0xA0, 0xA1, 0x10,  # LShift / RShift / Shift
    0xA4, 0xA5, 0x12,  # LAlt / RAlt / Alt
)
_CHECK_RELEASE_VKS = (0x01, 0x02, 0x10, 0x11, 0x12)


def _send_mouse_button_event(dw_flags: int) -> None:
    ev = _INPUT()
    ev.type = _INPUT_MOUSE
    ev.mi.dx = 0
    ev.mi.dy = 0
    ev.mi.mouseData = 0
    ev.mi.dwFlags = dw_flags
    ev.mi.time = 0
    ev.mi.dwExtraInfo = 0
    _user32.SendInput(1, ctypes.byref(ev), ctypes.sizeof(_INPUT))


def _release_held_inputs(extra_buttons=(), extra_vks=()) -> bool:
    """统一键鼠释放兜底钩子：必释显式记录集合 + GetAsyncKeyState 检出的按下态，最后复核高位归零。"""
    if sys.platform != "win32":
        return True
    _P2E_STATS["release_hook_calls"] += 1
    btn_set = set(extra_buttons or ())
    vk_set = set(extra_vks or ()) | set(_RELEASE_VKS)

    def _emit_once() -> None:
        events = []
        for vk in vk_set:
            if (vk in (extra_vks or ())) or (_user32.GetAsyncKeyState(vk) & 0x8000):
                ev = _INPUT()
                ev.type = _INPUT_KEYBOARD
                ev.ki.wVk = int(vk)
                ev.ki.wScan = 0
                ev.ki.dwFlags = _KEYEVENTF_KEYUP
                ev.ki.time = 0
                ev.ki.dwExtraInfo = 0
                events.append(ev)
        if ("left" in btn_set) or (_user32.GetAsyncKeyState(0x01) & 0x8000):
            ev = _INPUT()
            ev.type = _INPUT_MOUSE
            ev.mi.dx = 0
            ev.mi.dy = 0
            ev.mi.mouseData = 0
            ev.mi.dwFlags = _MOUSEEVENTF_LEFTUP
            ev.mi.time = 0
            ev.mi.dwExtraInfo = 0
            events.append(ev)
        if ("right" in btn_set) or (_user32.GetAsyncKeyState(0x02) & 0x8000):
            ev = _INPUT()
            ev.type = _INPUT_MOUSE
            ev.mi.dx = 0
            ev.mi.dy = 0
            ev.mi.mouseData = 0
            ev.mi.dwFlags = _MOUSEEVENTF_RIGHTUP
            ev.mi.time = 0
            ev.mi.dwExtraInfo = 0
            events.append(ev)
        if events:
            arr = (_INPUT * len(events))(*events)
            _user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))

    _emit_once()
    time.sleep(0.01)
    still_held = [vk for vk in _CHECK_RELEASE_VKS if (_user32.GetAsyncKeyState(vk) & 0x8000)]
    if still_held:
        # 补发一次强制抬起再复核
        _emit_once()
        time.sleep(0.015)
        still_held = [vk for vk in _CHECK_RELEASE_VKS if (_user32.GetAsyncKeyState(vk) & 0x8000)]
    return len(still_held) == 0


atexit.register(_release_held_inputs)


def _get_window_class(hwnd: int) -> str:
    if sys.platform != "win32" or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    n = _user32.GetClassNameW(hwnd, buf, 128)
    return buf.value if n > 0 else ""


def _get_window_pid(hwnd: int) -> int:
    if sys.platform != "win32" or not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _detect_modal_popup(target_hwnd: int) -> tuple:
    """检测 target_hwnd 是否被原生模态弹窗拦截（返回 (is_modal, modal_hwnd, reason)）。"""
    if sys.platform != "win32" or not target_hwnd or not _user32.IsWindow(target_hwnd):
        return False, None, None
    fg = int(_user32.GetForegroundWindow() or 0)
    enabled = bool(_user32.IsWindowEnabled(target_hwnd))
    popup = int(_user32.GetLastActivePopup(target_hwnd) or 0)

    if not enabled:
        mh = popup if (popup and popup != target_hwnd) else (fg if (fg and fg != target_hwnd) else None)
        return True, mh, "window_disabled"
    if popup and popup != target_hwnd and _user32.IsWindowVisible(popup):
        return True, popup, "active_popup"
    if fg and fg != target_hwnd:
        owner = int(_user32.GetWindow(fg, _GW_OWNER) or 0)
        if owner == target_hwnd:
            return True, fg, "owned_popup_foreground"
        fg_cls = _get_window_class(fg)
        if fg_cls == "#32770" and _get_window_pid(fg) == _get_window_pid(target_hwnd):
            return True, fg, "dialog_class_foreground"
    return False, None, None


def _is_anchor_verify_spec(spec) -> bool:
    """区分 P2d 局部锚点 verify 与旧版 P0b verify（确保 100% 向后兼容）。"""
    if not isinstance(spec, dict):
        return False
    p2d_keys = {"anchor_region", "diff_region", "min_diff", "max_anchor_drift", "anchor_threshold", "max_drift_threshold"}
    p0b_keys = {"diff", "region", "ignore_regions", "element_state", "window_title_contains", "wait_ms"}
    if set(spec.keys()) & p2d_keys:
        return True
    if not (set(spec.keys()) & p0b_keys) and "threshold" in spec:
        return True
    return False


def _validate_anchor_verify_spec(spec, default_diff_px, sw: int, sh: int, is_scroll: bool = False):
    """校验 P2d 局部锚点 verify 参数（纯内存），非法抛 ValueError。"""
    if spec is None:
        return None
    if not isinstance(spec, dict) or not spec:
        raise ValueError("verify 必须是非空对象")
    allowed = {"anchor_region", "diff_region", "min_diff", "threshold", "anchor_threshold", "max_anchor_drift", "max_drift_threshold"}
    extra = set(spec.keys()) - allowed
    if extra:
        raise ValueError(f"verify 含不支持的字段: {sorted(extra)}")

    anchor_px = None
    if spec.get("anchor_region") is not None:
        anchor_px = _norm_rect_to_px(spec["anchor_region"], sw, sh)

    diff_px = None
    if spec.get("diff_region") is not None:
        diff_px = _norm_rect_to_px(spec["diff_region"], sw, sh)
    elif anchor_px is None and default_diff_px is not None:
        diff_px = [
            max(0, min(sw - 1, int(default_diff_px[0]))),
            max(0, min(sh - 1, int(default_diff_px[1]))),
            max(1, min(sw, int(default_diff_px[2]))),
            max(1, min(sh, int(default_diff_px[3]))),
        ]
        if diff_px[2] <= diff_px[0] or diff_px[3] <= diff_px[1]:
            diff_px = None

    if anchor_px is None and diff_px is None:
        raise ValueError("verify 至少需提供 anchor_region 或 diff_region")

    single_anchor_mode = (anchor_px is not None and diff_px is None)
    if is_scroll:
        thr = spec.get("anchor_threshold", spec.get("threshold", spec.get("min_diff", DIFF_DEFAULT_THRESHOLD)))
        if not is_number(thr) or not (0.001 <= float(thr) <= 0.5):
            raise ValueError("verify.anchor_threshold 必须在 0.001-0.5 之间")
        default_drift = 0.85 if single_anchor_mode else ANCHOR_DEFAULT_MAX_DRIFT
        max_drift = spec.get("max_drift_threshold", spec.get("max_anchor_drift", default_drift))
        if not is_number(max_drift) or not (0.0 <= float(max_drift) <= 1.0):
            raise ValueError("verify.max_drift_threshold 必须在 0-1 之间")
    else:
        thr = spec.get("anchor_threshold", spec.get("min_diff", spec.get("threshold", DIFF_DEFAULT_THRESHOLD)))
        if not is_number(thr) or not (0.0 <= float(thr) <= 1.0):
            raise ValueError("verify.min_diff 必须在 0-1 之间")
        max_drift = spec.get("max_drift_threshold", spec.get("max_anchor_drift", ANCHOR_DEFAULT_MAX_DRIFT))
        if not is_number(max_drift) or not (0.0 <= float(max_drift) <= 1.0):
            raise ValueError("verify.max_anchor_drift 必须在 0-1 之间")

    return {
        "anchor_px": anchor_px,
        "diff_px": diff_px,
        "min_diff": float(thr),
        "max_anchor_drift": float(max_drift),
        "single_anchor_mode": single_anchor_mode,
    }


def _capture_anchor_before(plan: dict) -> tuple:
    """在内存抓取动作前 anchor_region 与 diff_region 帧（禁止落盘）。"""
    before = {"anchor": None, "diff": None}
    try:
        if plan["anchor_px"] is not None:
            before["anchor"] = ImageGrab.grab(bbox=tuple(plan["anchor_px"])).convert("RGB")
        if plan["diff_px"] is not None:
            before["diff"] = ImageGrab.grab(bbox=tuple(plan["diff_px"])).convert("RGB")
    except OSError as e:
        _release_anchor_images(before)
        return None, str(e)
    return before, None


def _release_anchor_images(before: dict) -> None:
    if not before:
        return
    for k in ("anchor", "diff"):
        if before.get(k) is not None:
            del before[k]
            before[k] = None


def _evaluate_anchor_after(plan: dict, before: dict, strict_ge: bool = True) -> dict:
    """计算局部锚点漂移与变化区 diff_ratio（纯内存，用后即释放图像帧）。"""
    anchor_matched = None
    anchor_drift = None
    diff_ratio = 0.0
    try:
        if plan["anchor_px"] is not None and before.get("anchor") is not None:
            after_a = ImageGrab.grab(bbox=tuple(plan["anchor_px"])).convert("RGB")
            ares = _compute_region_diff(before["anchor"], after_a, plan["anchor_px"], [], plan["max_anchor_drift"])
            del after_a
            anchor_drift = float(ares["diff_ratio"])
            anchor_matched = (anchor_drift <= plan["max_anchor_drift"])
        if plan["diff_px"] is not None and before.get("diff") is not None:
            after_d = ImageGrab.grab(bbox=tuple(plan["diff_px"])).convert("RGB")
            dres = _compute_region_diff(before["diff"], after_d, plan["diff_px"], [], plan["min_diff"])
            del after_d
            diff_ratio = float(dres["diff_ratio"])
    except OSError as e:
        return {"ok": False, "error": "capture_failed", "message": f"内存截屏失败: {e}", "diff_ratio": diff_ratio, "anchor_matched": anchor_matched, "anchor_drift": anchor_drift}
    finally:
        _release_anchor_images(before)

    if plan.get("single_anchor_mode") and anchor_drift is not None:
        diff_ratio = anchor_drift
        if anchor_matched is False:
            return {
                "ok": False,
                "error": "anchor_drift",
                "anchor_status": "drifted",
                "message": f"滚动局部帧突变 {diff_ratio:.6f} 超过最大漂移阈值 {plan['max_anchor_drift']}，页面可能已跳转或切屏",
                "diff_ratio": round(diff_ratio, 6),
                "anchor_matched": False,
                "anchor_drift": round(anchor_drift, 6),
            }
        passed_diff = (diff_ratio >= plan["min_diff"]) if strict_ge else (diff_ratio > plan["min_diff"])
        if not passed_diff:
            return {
                "ok": False,
                "error": "verify_failed",
                "anchor_status": "unchanged",
                "message": f"目标区域变化率 {diff_ratio:.6f} 未达阈值 {plan['min_diff']}（可能已触底或未滚动）",
                "diff_ratio": round(diff_ratio, 6),
                "anchor_matched": True,
                "anchor_drift": round(anchor_drift, 6),
            }
        return {
            "ok": True,
            "verify_passed": True,
            "anchor_status": "ok",
            "diff_ratio": round(diff_ratio, 6),
            "anchor_matched": True,
            "anchor_drift": round(anchor_drift, 6),
        }

    if anchor_matched is False:
        return {
            "ok": False,
            "error": "anchor_drift",
            "anchor_status": "drifted",
            "message": f"静态锚点区漂移 {anchor_drift:.6f} 超过阈值 {plan['max_anchor_drift']}，页面可能已跳转或被遮挡",
            "diff_ratio": round(diff_ratio, 6),
            "anchor_matched": False,
            "anchor_drift": round(anchor_drift, 6),
        }

    if plan["diff_px"] is not None:
        passed_diff = (diff_ratio >= plan["min_diff"]) if strict_ge else (diff_ratio > plan["min_diff"])
        if not passed_diff:
            return {
                "ok": False,
                "error": "verify_failed",
                "anchor_status": "unchanged",
                "message": f"目标区域变化率 {diff_ratio:.6f} 未达阈值 {plan['min_diff']}（可能已触底或未聚焦滚动容器）",
                "diff_ratio": round(diff_ratio, 6),
                "anchor_matched": anchor_matched,
                "anchor_drift": round(anchor_drift, 6) if anchor_drift is not None else None,
            }

    return {
        "ok": True,
        "verify_passed": True,
        "anchor_status": "ok",
        "diff_ratio": round(diff_ratio, 6),
        "anchor_matched": anchor_matched,
        "anchor_drift": round(anchor_drift, 6) if anchor_drift is not None else None,
    }


@app.post("/scroll")
def scroll():
    d = get_json_dict()
    if d is None:
        return jsonify(ok=False, error="JSON 必须是对象"), 400
    amount = d.get("amount", 0)
    if not isinstance(amount, int) or isinstance(amount, bool) \
            or not (-20 <= amount <= 20):
        return jsonify(ok=False, error="amount 必须是 -20 到 20 的整数（格数）"), 400
    pos = None
    if ("x" in d) ^ ("y" in d):
        return jsonify(ok=False, error="x 和 y 必须同时提供"), 400
    if "x" in d and "y" in d:
        try:
            pos = to_pixel(d["x"], d["y"])
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
    delta = amount * 120 if sys.platform == "win32" else amount
    sw, sh = _get_screen_size()
    default_region = _default_region_for_point(pos[0], pos[1], sw, sh) if pos else _default_region_for_fg(sw, sh)
    raw_verify = d.get("verify")
    if raw_verify is None and any(k in d for k in ("anchor_region", "anchor_threshold", "max_drift_threshold")):
        raw_verify = {}
        if "anchor_region" in d:
            raw_verify["anchor_region"] = d["anchor_region"]
        if "anchor_threshold" in d:
            raw_verify["anchor_threshold"] = d["anchor_threshold"]
        if "max_drift_threshold" in d:
            raw_verify["max_drift_threshold"] = d["max_drift_threshold"]

    # P2d/M2：若传入局部锚点 verify（或仅 threshold/anchor_region），走复用锚点校验分支（不破坏旧接口）
    if raw_verify is not None and _is_anchor_verify_spec(raw_verify):
        try:
            aplan = _validate_anchor_verify_spec(raw_verify, default_region, sw, sh, is_scroll=True)
        except ValueError as e:
            return _p2b_error("bad_params", str(e), 400)
        fg_hwnd = int(_user32.GetForegroundWindow() or 0) if sys.platform == "win32" else 0
        if sys.platform == "win32" and not fg_hwnd:
            return _p2b_error("foreground_lost", "当前无前台窗口，拒绝滚动", 409)
        with action_slot() as got:
            if not got:
                return _p2b_error("state_conflict", "上一个操作尚未完成", 409)
            before, berr = _capture_anchor_before(aplan)
            if berr:
                return _p2b_error("capture_failed", f"滚动前截屏失败: {berr}", 500)
            try:
                if pos:
                    pyautogui.moveTo(*pos)
                pyautogui.scroll(delta)
            except Exception as e:
                _release_anchor_images(before)
                _release_held_inputs()
                return _p2b_error("scroll_failed", f"滚动执行失败: {e}", 500)
            time.sleep(0.25)
            after_fg = int(_user32.GetForegroundWindow() or 0) if sys.platform == "win32" else fg_hwnd
        # 滚动后强制使当前窗口旧 UIA 快照失活并递增 scroll_epoch，防虚拟列表复用旧 element_ref
        cur_epoch = 0
        if fg_hwnd:
            cur_epoch = UIA_SNAPSHOT_STORE.invalidate_hwnd(fg_hwnd)
            _P2D_STATS["scroll_invalidations"] += 1
        if sys.platform == "win32" and fg_hwnd and after_fg != fg_hwnd:
            _release_anchor_images(before)
            log(f"scroll {amount} foreground_lost before={fg_hwnd} after={after_fg}")
            return _p2b_error(
                "foreground_lost",
                "滚动期间前台窗口发生变化，拒绝继续",
                409,
                anchor_status="foreground_lost",
                scroll_epoch=cur_epoch,
            )
        vres = _evaluate_anchor_after(aplan, before, strict_ge=True)
        if not vres["ok"]:
            status = 500 if vres["error"] == "capture_failed" else 422
            extra = {
                "verify_passed": False,
                "diff_ratio": vres["diff_ratio"],
                "anchor_status": vres.get("anchor_status", vres["error"]),
                "scroll_epoch": cur_epoch,
            }
            if vres.get("anchor_matched") is not None:
                extra["anchor_matched"] = vres["anchor_matched"]
            if vres.get("anchor_drift") is not None:
                extra["anchor_drift"] = vres["anchor_drift"]
            log(f"scroll {amount} anchor_verify={vres['error']} diff={vres['diff_ratio']}")
            return _p2b_error(vres["error"], vres["message"], status, **extra)
        resp = {
            "ok": True,
            "verify_passed": True,
            "anchor_status": vres.get("anchor_status", "ok"),
            "diff_ratio": vres["diff_ratio"],
            "scroll_epoch": cur_epoch,
            "refresh_elements_recommended": True,
        }
        if vres.get("anchor_matched") is not None:
            resp["anchor_matched"] = vres["anchor_matched"]
        if vres.get("anchor_drift") is not None:
            resp["anchor_drift"] = vres["anchor_drift"]
        log(f"scroll {amount} anchor_verify=ok diff={vres['diff_ratio']}")
        return jsonify(resp), 200

    scroll_meta = {"scroll_epoch": None}

    def _do_scroll():
        if pos:
            pyautogui.moveTo(*pos)
        pyautogui.scroll(delta)
        if sys.platform == "win32":
            fg_h = int(_user32.GetForegroundWindow() or 0)
            if fg_h:
                scroll_meta["scroll_epoch"] = UIA_SNAPSHOT_STORE.invalidate_hwnd(fg_h)
                _P2D_STATS["scroll_invalidations"] += 1
        return None

    res = _run_action_with_verify(_do_scroll, raw_verify, default_region, f"scroll {amount}")
    if scroll_meta["scroll_epoch"] is not None:
        if isinstance(res, tuple):
            resp_obj, st = res
            payload = resp_obj.get_json()
            if isinstance(payload, dict) and payload.get("ok"):
                payload["scroll_epoch"] = scroll_meta["scroll_epoch"]
                return jsonify(payload), st
        else:
            payload = res.get_json()
            if isinstance(payload, dict) and payload.get("ok"):
                payload["scroll_epoch"] = scroll_meta["scroll_epoch"]
                return jsonify(payload), res.status_code
    return res


def send_unicode_text(text: str) -> None:
    """Windows: SendInput + KEYEVENTF_UNICODE 逐字符注入。"""
    pyautogui.failSafeCheck()
    for ch in text:
        units = ch.encode("utf-16-le")
        codes = [int.from_bytes(units[i:i + 2], "little")
                 for i in range(0, len(units), 2)]
        events = []
        for code in codes:
            for flags in (_KEYEVENTF_UNICODE, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP):
                ev = _INPUT()
                ev.type = _INPUT_KEYBOARD
                ev.ki.wVk = 0
                ev.ki.wScan = code
                ev.ki.dwFlags = flags
                ev.ki.time = 0
                ev.ki.dwExtraInfo = 0
                events.append(ev)
        arr = (_INPUT * len(events))(*events)
        sent = _user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
        if sent != len(events):
            raise OSError(
                f"SendInput 只送出 {sent}/{len(events)} 个事件，"
                f"Win32 错误码 {ctypes.get_last_error()}"
                "（87=参数错误；0 且无错误码时查 ToDesk 等远控拦截）"
            )
        time.sleep(0.015)


@app.post("/type")
def typ():
    d = get_json_dict()
    if d is None:
        return jsonify(ok=False, error="JSON 必须是对象"), 400
    text = d.get("text", "")
    if not isinstance(text, str) or not text:
        return jsonify(ok=False, error="text 为空"), 400
    if len(text) > MAX_TYPE_LEN:
        return jsonify(ok=False, error=f"text 超过 {MAX_TYPE_LEN} 字符上限"), 400
    if any(unicodedata.category(c) in ("Cc", "Cs") or c in ("\u2028", "\u2029") for c in text):
        return jsonify(ok=False, error="不支持换行/制表等控制字符或非法字符"), 400
    sw, sh = _get_screen_size()
    default_region = _default_region_for_fg(sw, sh)

    def _do_type():
        try:
            if sys.platform == "win32":
                send_unicode_text(text)
            elif all(32 <= ord(c) <= 126 for c in text):
                pyautogui.write(text, interval=0.01)
            else:
                return jsonify(ok=False, error="非 Windows 只支持可打印 ASCII"), 400
        except OSError as e:
            return jsonify(ok=False, error=str(e)), 500
        return None

    return _run_action_with_verify(_do_type, d.get("verify"), default_region, f"type {len(text)} chars")


@app.post("/key")
def key():
    d = get_json_dict()
    if d is None:
        return api_error("bad_params", "JSON 必须是对象", 400)
    if "keys" in d:
        keys = d["keys"]
    elif d.get("key"):
        keys = [d["key"]]
    else:
        keys = []
    tier, norm_keys, err = _classify_and_validate_keys(keys)
    if tier == "hard_blocked":
        log("key blocked_key_combo")
        return api_error(err[0], err[1], err[2])
    if tier == "invalid":
        return api_error(err[0], err[1], err[2])

    sw, sh = _get_screen_size()
    default_region = _default_region_for_fg(sw, sh)
    shown = "+".join(k if len(k) > 1 else "*" for k in norm_keys)

    def _do_key():
        if len(norm_keys) == 1:
            pyautogui.press(norm_keys[0])
        else:
            pyautogui.hotkey(*norm_keys)
        return None

    if tier == "controlled_confirm":
        ctok = d.get("confirm_token")
        if ctok is not None:
            if not isinstance(ctok, str) or not ctok.strip() or len(ctok) > 128:
                return api_error("confirm_token_invalid", "confirm_token 非法", 403)
            ok_tok, terr = CONFIRM_STORE.verify_and_consume_token(
                ctok,
                "key_alt_f4",
                {"keys": norm_keys},
                "foreground",
            )
            if not ok_tok:
                log("key alt+f4 confirm_token_invalid")
                return api_error("confirm_token_invalid", terr[1], 403)
            return _run_action_with_verify(_do_key, d.get("verify"), default_region, f"key {shown}")

        verify_spec = d.get("verify")

        def _exec_controlled_key(_params):
            res = _run_action_with_verify(_do_key, verify_spec, default_region, f"key {shown}")
            if isinstance(res, tuple):
                resp_obj, st = res
                return resp_obj.get_json(), st
            return res.get_json(), res.status_code

        pend, perr = CONFIRM_STORE.create(
            action="key_alt_f4",
            canonical_params={"keys": norm_keys},
            target="foreground",
            summary=f"执行受控快捷键 {'+'.join(norm_keys)} 关闭当前窗口",
            executor=_exec_controlled_key,
        )
        if perr:
            return api_error(perr[0], perr[1], perr[2])
        log("key alt+f4 confirm_required")
        return _json_no_disposition(pend, 200)

    return _run_action_with_verify(_do_key, d.get("verify"), default_region, f"key {shown}")


# ---------------------------------------------------------------------------
# P1a: confirm / file (transfer 隔离) / clipboard (STA) / batch (轻量)
# ---------------------------------------------------------------------------

@app.post("/confirm")
def confirm():
    """两阶段绑定确认：只接受 confirm_id，拒绝重传任何业务参数，CAS 原子单次消费。"""
    d = get_json_dict()
    if d is None:
        return api_error("bad_params", "JSON 必须是对象", 400)
    if set(d.keys()) != {"confirm_id"}:
        return api_error("bad_params", "confirm 仅允许传 confirm_id，禁止重传或篡改参数", 400)
    cid = d.get("confirm_id")
    if not isinstance(cid, str) or not cid.strip() or len(cid) > 128:
        return api_error("bad_params", "confirm_id 必须是非空字符串", 400)
    result, err = CONFIRM_STORE.consume_and_execute(cid.strip())
    if err:
        log(f"confirm rejected {err[0]}")
        return _json_no_disposition({"ok": False, "error": err[0], "detail": err[1]}, err[2])
    payload, status = result
    log(f"confirm executed status={status} ok={payload.get('ok')}")
    return _json_no_disposition(payload, status)


@app.get("/file")
def file_read():
    """读取 transfer 目录内普通数据文件（联动绑定式 confirm，响应禁 Content-Disposition）。"""
    name = request.args.get("name", None)
    payload, err = TRANSFER_MGR.prepare_read(name)
    if err:
        log(f"file_read denied {err[0]}")
        return _json_no_disposition({"ok": False, "error": err[0], "detail": err[1]}, err[2])
    log("file_read confirm_required")
    return _json_no_disposition(payload, 200)


@app.post("/file")
def file_write():
    """写入/覆盖 transfer 目录内普通数据文件（联动绑定式 confirm，默认禁覆盖）。"""
    d = get_json_dict()
    if d is None:
        return _json_no_disposition({"ok": False, "error": "bad_params", "detail": "JSON 必须是对象"}, 400)
    extra = set(d.keys()) - {"name", "content_b64", "overwrite"}
    if extra:
        return _json_no_disposition({"ok": False, "error": "bad_params", "detail": f"不支持的字段: {sorted(extra)}"}, 400)
    overwrite = d.get("overwrite", False)
    payload, err = TRANSFER_MGR.prepare_write(d.get("name"), d.get("content_b64"), overwrite)
    if err:
        log(f"file_write denied {err[0]}")
        return _json_no_disposition({"ok": False, "error": err[0], "detail": err[1]}, err[2])
    log(f"{payload['action']} confirm_required")
    return _json_no_disposition(payload, 200)


@app.delete("/file")
def file_delete():
    """删除 transfer 目录内普通数据文件（强制联动绑定式 confirm）。"""
    name = request.args.get("name", None)
    payload, err = TRANSFER_MGR.prepare_delete(name)
    if err:
        log(f"file_delete denied {err[0]}")
        return _json_no_disposition({"ok": False, "error": err[0], "detail": err[1]}, err[2])
    log("file_delete confirm_required")
    return _json_no_disposition(payload, 200)


@app.get("/clipboard")
def clipboard_get():
    """经专用 STA 线程读取剪贴板文本（非文本返 not_text，内容不进日志）。"""
    res = CLIPBOARD_MGR.read()
    status = 409 if res.get("error") == "clipboard_busy" else 200
    log(f"clipboard_get ok={res.get('ok')} err={res.get('error')}")
    return jsonify(res), status


@app.post("/clipboard")
def clipboard_post():
    """经专用 STA 线程写入剪贴板并可选哈希校验自动恢复（内容不进日志）。"""
    d = get_json_dict()
    if d is None:
        return api_error("bad_params", "JSON 必须是对象", 400)
    extra = set(d.keys()) - {"text", "restore_after_ms"}
    if extra:
        return api_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)
    text = d.get("text")
    if not isinstance(text, str) or len(text) > CLIPBOARD_MAX_TEXT_LEN:
        return api_error("bad_params", f"text 必须是字符串且不超过 {CLIPBOARD_MAX_TEXT_LEN} 字符", 400)
    restore_ms = d.get("restore_after_ms", 0)
    if not isinstance(restore_ms, int) or isinstance(restore_ms, bool) or not (0 <= restore_ms <= CLIPBOARD_MAX_RESTORE_MS):
        return api_error("bad_params", f"restore_after_ms 必须是 0-{CLIPBOARD_MAX_RESTORE_MS} 的整数", 400)
    res = CLIPBOARD_MGR.write(text, restore_ms)
    if not res.get("ok"):
        code = 409 if res.get("error") in ("clipboard_busy", "not_text") else 500
        log(f"clipboard_post failed err={res.get('error')}")
        return jsonify(res), code
    log(f"clipboard_post ok len={len(text)} restore_ms={restore_ms}")
    return jsonify(res), 200


# ---------------------------------------------------------------------------
# P2b: 多格式剪贴板保全 POST /clipboard/formats + 粘贴优先 POST /paste
# ---------------------------------------------------------------------------

_P2B_DEDUP_TTL_S = 300.0
_P2B_DEDUP_MAX = 256
_p2b_dedup_lock = threading.Lock()
_p2b_dedup_cache = {}  # (endpoint, request_id) -> {"ts": float, "resp": dict, "status": int}


def _p2b_error(code: str, message: str, status: int, request_id=None, retryable: bool = False, **extra):
    payload = {
        "ok": False,
        "error": code,
        "message": message,
        "retryable": bool(retryable),
    }
    if request_id is not None:
        payload["request_id"] = request_id
    payload.update(extra)
    return jsonify(payload), status


def _p2b_dedup_get(endpoint: str, request_id):
    if not request_id:
        return None
    now = time.monotonic()
    with _p2b_dedup_lock:
        expired = [k for k, v in _p2b_dedup_cache.items() if now - v["ts"] > _P2B_DEDUP_TTL_S]
        for k in expired:
            _p2b_dedup_cache.pop(k, None)
        return _p2b_dedup_cache.get((endpoint, request_id))


def _p2b_dedup_put(endpoint: str, request_id, resp_obj: dict, status: int) -> None:
    if not request_id:
        return
    now = time.monotonic()
    with _p2b_dedup_lock:
        if len(_p2b_dedup_cache) >= _P2B_DEDUP_MAX:
            oldest = min(_p2b_dedup_cache.items(), key=lambda kv: kv[1]["ts"])[0]
            _p2b_dedup_cache.pop(oldest, None)
        _p2b_dedup_cache[(endpoint, request_id)] = {"ts": now, "resp": dict(resp_obj), "status": int(status)}


@app.post("/clipboard/formats")
def clipboard_formats_post():
    """多格式剪贴板保全（text / image_png_b64 / files / html）；含 files 强绑 confirm_token。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    allowed = {"items", "capture_snapshot", "snapshot_ttl_ms", "confirm_token", "request_id"}
    extra = set(d.keys()) - allowed
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)

    req_id = d.get("request_id")
    if req_id is not None:
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            return _p2b_error("bad_params", "request_id 必须是非空字符串（<=128）", 400)
        req_id = req_id.strip()
        cached = _p2b_dedup_get("clipboard_formats", req_id)
        if cached is not None:
            return jsonify(cached["resp"]), cached["status"]

    items = d.get("items")
    if not isinstance(items, dict) or not items:
        return _p2b_error("bad_params", "items 必须是非空对象", 400, req_id)
    bad_item_keys = set(items.keys()) - {"text", "image_png_b64", "files", "html"}
    if bad_item_keys:
        return _p2b_error("bad_params", f"items 不支持的格式键: {sorted(bad_item_keys)}", 400, req_id)

    capture_snapshot = d.get("capture_snapshot", True)
    if not isinstance(capture_snapshot, bool):
        return _p2b_error("bad_params", "capture_snapshot 必须是布尔值", 400, req_id)
    snapshot_ttl_ms = d.get("snapshot_ttl_ms", SNAPSHOT_TTL_DEFAULT_MS)
    if not isinstance(snapshot_ttl_ms, int) or isinstance(snapshot_ttl_ms, bool) or not (SNAPSHOT_TTL_MIN_MS <= snapshot_ttl_ms <= SNAPSHOT_TTL_MAX_MS):
        return _p2b_error("bad_params", f"snapshot_ttl_ms 必须是 {SNAPSHOT_TTL_MIN_MS}-{SNAPSHOT_TTL_MAX_MS} 的整数", 400, req_id)

    fmt_payloads = {}
    applied_formats = []
    pure_text = None

    if "text" in items:
        t = items["text"]
        if not isinstance(t, str):
            return _p2b_error("bad_params", "items.text 必须是字符串", 400, req_id)
        if len(t.encode("utf-8")) > FMT_TEXT_MAX_BYTES:
            return _p2b_error("payload_too_large", "items.text 超过 1MiB UTF-8 上限", 413, req_id)
        fmt_payloads[CF_UNICODETEXT] = (t + "\x00").encode("utf-16-le")
        applied_formats.append("text")
        if set(items.keys()) == {"text"}:
            pure_text = t

    if "html" in items:
        h_str = items["html"]
        if not isinstance(h_str, str):
            return _p2b_error("bad_params", "items.html 必须是字符串", 400, req_id)
        if len(h_str.encode("utf-8")) > FMT_HTML_MAX_BYTES:
            return _p2b_error("payload_too_large", "items.html 超过 1MiB UTF-8 上限", 413, req_id)
        if not CF_HTML:
            return _p2b_error("clipboard_write_failed", "系统未注册 HTML Format 剪贴板格式", 500, req_id)
        fmt_payloads[CF_HTML] = build_cf_html(h_str)
        applied_formats.append("html")

    if "image_png_b64" in items:
        png_res, png_err = decode_png_and_build_dib(items["image_png_b64"])
        if png_err:
            return _p2b_error(png_err[0], png_err[1], png_err[2], req_id)
        png_bytes, dib_bytes = png_res
        fmt_payloads[CF_DIB] = dib_bytes
        if CF_PNG:
            fmt_payloads[CF_PNG] = png_bytes
            applied_formats.extend(["image_dib", "image_png"])
        else:
            applied_formats.append("image_dib")

    if "files" in items:
        hdrop_res, hdrop_err = TRANSFER_MGR.resolve_hdrop_files(items["files"])
        if hdrop_err:
            log(f"clipboard_formats files denied {hdrop_err[0]}")
            return _p2b_error(hdrop_err[0], hdrop_err[1], hdrop_err[2], req_id)
        expected_params = {
            "files": sorted(set(hdrop_res["names"])),
            "paths_sha256": hdrop_res["paths_sha256"],
        }
        expected_target = hdrop_res["target"]
        hdrop_bytes = build_cf_hdrop(hdrop_res["paths"])
        fmt_payloads[CF_HDROP] = hdrop_bytes
        applied_formats.append("files")

        ctok = d.get("confirm_token")
        if not ctok:
            # 绑定路径列表哈希签发单次 confirm_token，返回 403 confirm_token_required
            def _exec_bound_hdrop(_params):
                r, e = CLIPBOARD_MGR.apply_formats(
                    fmt_payloads, applied_formats, capture_snapshot, snapshot_ttl_ms, pure_text
                )
                if e:
                    return ({"ok": False, "error": e[0], "message": e[1], "retryable": False}, e[2])
                return (r, 200)

            pend, perr = CONFIRM_STORE.create(
                action="clipboard_hdrop",
                canonical_params=expected_params,
                target=expected_target,
                summary=f"CF_HDROP {len(expected_params['files'])} 个 transfer 文件",
                executor=_exec_bound_hdrop,
                payload_bytes=0,
            )
            if perr:
                return _p2b_error(perr[0], perr[1], perr[2], req_id)
            log(f"clipboard_formats confirm_token_required files={len(expected_params['files'])}")
            return _p2b_error(
                "confirm_token_required",
                "CF_HDROP 需携带绑定路径列表哈希的 confirm_token",
                403,
                req_id,
                confirm_token=pend["confirm_id"],
                paths_sha256=expected_params["paths_sha256"],
                expires_at=pend["expires_at"],
            )

        ok_tok, terr = CONFIRM_STORE.verify_and_consume_token(
            ctok, "clipboard_hdrop", expected_params, expected_target
        )
        if not ok_tok:
            log(f"clipboard_formats confirm_token_invalid")
            return _p2b_error(terr[0], terr[1], terr[2], req_id)

    res, werr = CLIPBOARD_MGR.apply_formats(
        fmt_payloads, applied_formats, capture_snapshot, snapshot_ttl_ms, pure_text
    )
    if werr:
        log(f"clipboard_formats failed {werr[0]}")
        return _p2b_error(werr[0], werr[1], werr[2], req_id)
    _p2b_dedup_put("clipboard_formats", req_id, res, 200)
    log(f"clipboard_formats ok formats={','.join(applied_formats)} snap={bool(res.get('snapshot_id'))}")
    return jsonify(res), 200


@app.post("/paste")
def paste():
    """粘贴优先（Ctrl+V）：强校验前台 hwnd，支持纯文本分块，恢复前序列号+哈希双校验，禁静默降级 /type。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    allowed = {"target_hwnd", "snapshot_id", "restore", "strict_restore", "chunk_chars", "fallback_type", "request_id", "confirm_token"}
    extra = set(d.keys()) - allowed
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)

    req_id = d.get("request_id")
    if req_id is not None:
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            return _p2b_error("bad_params", "request_id 必须是非空字符串（<=128）", 400)
        req_id = req_id.strip()
        cached = _p2b_dedup_get("paste", req_id)
        if cached is not None:
            return jsonify(cached["resp"]), cached["status"]

    target_hwnd = d.get("target_hwnd")
    if not isinstance(target_hwnd, int) or isinstance(target_hwnd, bool) or target_hwnd <= 0:
        return _p2b_error("bad_params", "target_hwnd 必填且为正整数", 400, req_id)
    if not _user32.IsWindow(target_hwnd):
        return _p2b_error("window_not_found", f"目标窗口不存在: {target_hwnd}", 404, req_id)

    snapshot_id = d.get("snapshot_id")
    if snapshot_id is not None and (not isinstance(snapshot_id, str) or not snapshot_id.strip()):
        return _p2b_error("bad_params", "snapshot_id 必须是非空字符串", 400, req_id)
    if snapshot_id is not None:
        snapshot_id = snapshot_id.strip()

    restore = d.get("restore", True)
    strict_restore = d.get("strict_restore", False)
    fallback_type = d.get("fallback_type", False)
    if not isinstance(restore, bool) or not isinstance(strict_restore, bool) or not isinstance(fallback_type, bool):
        return _p2b_error("bad_params", "restore / strict_restore / fallback_type 必须是布尔值", 400, req_id)

    chunk_chars = d.get("chunk_chars")
    if chunk_chars is not None:
        if not isinstance(chunk_chars, int) or isinstance(chunk_chars, bool) or not (200 <= chunk_chars <= 4000):
            return _p2b_error("bad_params", "chunk_chars 必须是 200-4000 的整数", 400, req_id)

    # 校验前台（不自动抢焦点）
    cur_fg = int(_user32.GetForegroundWindow() or 0)
    if cur_fg != target_hwnd:
        log("paste foreground_lost")
        return _p2b_error("foreground_lost", "目标窗口不在前台，拒绝发送 Ctrl+V", 409, req_id)

    snap_info = None
    if snapshot_id is not None:
        snap_info, snap_err = CLIPBOARD_MGR.get_snapshot_info(snapshot_id)
        if snap_err:
            return _p2b_error(snap_err[0], snap_err[1], snap_err[2], req_id)

    method = "clipboard"
    ctrl_v_sent = False
    pure_text = snap_info["pure_text"] if snap_info else None
    use_chunks = (chunk_chars is not None and pure_text is not None and len(pure_text) > chunk_chars)

    with action_slot() as got:
        if not got:
            return _p2b_error("clipboard_busy", "上一个键鼠操作尚未完成", 409, req_id)
        try:
            if use_chunks:
                method = "chunked_clipboard"
                chunks = [pure_text[i:i + chunk_chars] for i in range(0, len(pure_text), chunk_chars)]
                for ci, ch_txt in enumerate(chunks):
                    if int(_user32.GetForegroundWindow() or 0) != target_hwnd:
                        return _p2b_error("foreground_lost", f"分块粘贴第 {ci} 块前失焦，已中止", 409, req_id)
                    ok_w, werr = CLIPBOARD_MGR.write_chunk_for_snapshot(snapshot_id, ch_txt)
                    if not ok_w:
                        # 仅当第 0 块尚未发 Ctrl+V 且明确请求 fallback_type 且 <=200 字纯文本时才允许回退
                        if (not ctrl_v_sent) and fallback_type and pure_text is not None and len(pure_text) <= 200:
                            send_unicode_text(pure_text)
                            method = "fallback_type"
                            break
                        return _p2b_error(werr[0], werr[1], werr[2], req_id)
                    if int(_user32.GetForegroundWindow() or 0) != target_hwnd:
                        return _p2b_error("foreground_lost", "发送 Ctrl+V 前窗口失焦", 409, req_id)
                    pyautogui.hotkey("ctrl", "v")
                    ctrl_v_sent = True
                    time.sleep(0.08)
            else:
                if int(_user32.GetForegroundWindow() or 0) != target_hwnd:
                    return _p2b_error("foreground_lost", "发送 Ctrl+V 前窗口失焦", 409, req_id)
                pyautogui.hotkey("ctrl", "v")
                ctrl_v_sent = True
                # 富格式/图片/文件留略长读取窗口，防止恢复过快导致目标读空
                applied = snap_info["applied_formats"] if snap_info else []
                is_rich = any(f in applied for f in ("image_png", "image_dib", "html", "files"))
                time.sleep(0.22 if is_rich else 0.14)
        except Exception as e:
            if (not ctrl_v_sent) and fallback_type and pure_text is not None and len(pure_text) <= 200:
                try:
                    send_unicode_text(pure_text)
                    method = "fallback_type"
                except Exception as e2:
                    return _p2b_error("paste_failed", f"粘贴与回退均失败: {e2}", 500, req_id)
            else:
                return _p2b_error("paste_failed", f"粘贴失败（不自动重试）: {e}", 500, req_id)

    restored = False
    restore_status = "skipped_not_requested"
    if snapshot_id is not None and restore:
        rinfo = CLIPBOARD_MGR.restore_snapshot(snapshot_id, strict_restore=strict_restore)
        restored = bool(rinfo.get("restored"))
        restore_status = rinfo.get("restore_status", "skipped_busy")
        if strict_restore and rinfo.get("conflict"):
            resp_obj = {
                "ok": False,
                "error": "clipboard_overwritten",
                "message": "恢复前检测到剪贴板已被修改，已放弃恢复并保留用户新内容",
                "retryable": False,
                "method": method,
                "restored": False,
                "restore_status": restore_status,
            }
            if req_id is not None:
                resp_obj["request_id"] = req_id
            _p2b_dedup_put("paste", req_id, resp_obj, 409)
            log("paste clipboard_overwritten strict")
            return jsonify(resp_obj), 409

    resp_obj = {
        "ok": True,
        "method": method,
        "restored": restored,
        "restore_status": restore_status,
    }
    if req_id is not None:
        resp_obj["request_id"] = req_id
    _p2b_dedup_put("paste", req_id, resp_obj, 200)
    log(f"paste ok method={method} restore_status={restore_status}")
    return jsonify(resp_obj), 200


# ---------------------------------------------------------------------------
# P2c: UIA 预热探针 POST /uia/probe + 受控 POST /uia/invoke + POST /uia/set_value
# ---------------------------------------------------------------------------

def _parse_optional_req_id(d: dict):
    req_id = d.get("request_id")
    if req_id is None:
        return None, None
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        return None, "request_id 必须是非空字符串（<=128）"
    return req_id.strip(), None


def _parse_element_ref(raw_ref):
    if not isinstance(raw_ref, dict):
        return None, "element_ref 必填且必须是对象"
    keys = set(raw_ref.keys())
    required = {"hwnd", "snapshot_id", "runtime_id_hash"}
    if not required.issubset(keys) or not keys.issubset(required | {"scroll_epoch"}):
        return None, "element_ref 必须包含 hwnd、snapshot_id、runtime_id_hash（可选 scroll_epoch）"
    hwnd = raw_ref.get("hwnd")
    if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0:
        return None, "element_ref.hwnd 必须是正整数"
    snap_id = raw_ref.get("snapshot_id")
    if not isinstance(snap_id, str) or not snap_id.strip() or len(snap_id) > 64:
        return None, "element_ref.snapshot_id 必须是非空字符串"
    rid_hash = raw_ref.get("runtime_id_hash")
    if not isinstance(rid_hash, str) or not rid_hash.strip() or len(rid_hash) > 64:
        return None, "element_ref.runtime_id_hash 必须是非空字符串"
    if "scroll_epoch" in raw_ref:
        ep = raw_ref["scroll_epoch"]
        if not isinstance(ep, int) or isinstance(ep, bool) or ep < 0:
            return None, "element_ref.scroll_epoch 必须是非负整数"
    return (int(hwnd), snap_id.strip(), rid_hash.strip()), None


def _parse_uia_verify_spec(spec, allowed_modes: tuple, default_mode, allow_state_eq: bool, sw: int, sh: int):
    if spec is None:
        if default_mode is None:
            return None, "verify 必填且必须是对象"
        spec = {"mode": default_mode}
    if not isinstance(spec, dict) or not spec:
        return None, "verify 必须是非空对象"
    allowed_keys = {"mode", "diff_region", "threshold"} | ({"state_eq"} if allow_state_eq else set())
    extra = set(spec.keys()) - allowed_keys
    if extra:
        return None, f"verify 含不支持的字段: {sorted(extra)}"
    mode = spec.get("mode", default_mode)
    if mode not in allowed_modes:
        return None, f"verify.mode 仅支持 {list(allowed_modes)}"

    threshold = spec.get("threshold", DIFF_DEFAULT_THRESHOLD)
    if not is_number(threshold) or not (UIA_VERIFY_MIN_THRESHOLD <= float(threshold) <= UIA_VERIFY_MAX_THRESHOLD):
        return None, f"verify.threshold 必须在 {UIA_VERIFY_MIN_THRESHOLD}-{UIA_VERIFY_MAX_THRESHOLD} 之间"

    diff_region_px = None
    if spec.get("diff_region") is not None:
        try:
            diff_region_px = _norm_rect_to_px(spec["diff_region"], sw, sh)
        except ValueError as e:
            return None, str(e)

    state_eq = None
    if allow_state_eq and spec.get("state_eq") is not None:
        se = spec["state_eq"]
        if not isinstance(se, dict) or not se:
            return None, "verify.state_eq 必须是非空对象"
        ok_keys = {"name", "name_contains", "enabled", "checked", "value", "selected", "toggle_state", "is_expanded"}
        bad_k = set(se.keys()) - ok_keys
        if bad_k:
            return None, f"verify.state_eq 含不支持的字段: {sorted(bad_k)}"
        state_eq = dict(se)

    return {
        "mode": mode,
        "threshold": float(threshold),
        "diff_region_px": diff_region_px,
        "state_eq": state_eq,
    }, None


def _clamp_rect_px(rect_px, sw: int, sh: int, pad: int = 4):
    x0, y0, x1, y1 = rect_px
    px0 = max(0, min(sw - 1, int(x0) - pad))
    py0 = max(0, min(sh - 1, int(y0) - pad))
    px1 = max(px0 + 1, min(sw, int(x1) + pad))
    py1 = max(py0 + 1, min(sh, int(y1) + pad))
    return [px0, py0, px1, py1]


def _check_uia_state_change(before_state: dict, after_state: dict, vanished: bool, state_eq) -> bool:
    if state_eq is not None:
        if vanished:
            return False
        for k, expected in state_eq.items():
            if k == "name_contains":
                if not isinstance(expected, str) or expected.lower() not in str(after_state.get("name", "")).lower():
                    return False
            else:
                if after_state.get(k) != expected:
                    return False
        return True
    if vanished:
        return True
    for k in UIA_STATE_COMPARE_KEYS:
        if k in before_state or k in after_state:
            if before_state.get(k) != after_state.get(k):
                return True
    return False


def _grab_region_safe(rect_px):
    try:
        return ImageGrab.grab(bbox=tuple(rect_px)).convert("RGB"), None
    except OSError as e:
        return None, str(e)


@app.post("/uia/probe")
def uia_probe():
    """在独立 uia_worker 子进程内发送非阻塞 WM_GETOBJECT 预热探针，绝不拖垮主线程 /health。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    extra = set(d.keys()) - {"hwnd", "timeout_ms", "request_id"}
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)
    req_id, rerr = _parse_optional_req_id(d)
    if rerr:
        return _p2b_error("bad_params", rerr, 400)

    hwnd = d.get("hwnd")
    if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0:
        return _p2b_error("bad_params", "hwnd 必填且为正整数", 400, req_id)
    timeout_ms = d.get("timeout_ms", UIA_PROBE_DEFAULT_TIMEOUT_MS)
    if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not (UIA_PROBE_MIN_TIMEOUT_MS <= timeout_ms <= UIA_PROBE_MAX_TIMEOUT_MS):
        return _p2b_error("bad_params", f"timeout_ms 必须是 {UIA_PROBE_MIN_TIMEOUT_MS}-{UIA_PROBE_MAX_TIMEOUT_MS} 的整数", 400, req_id)

    if not _user32.IsWindow(hwnd):
        UIA_SNAPSHOT_STORE.invalidate_hwnd(hwnd)
        return _p2b_error("window_not_found", f"目标窗口不存在: {hwnd}", 404, req_id)

    res = UIA_WORKER.probe(hwnd=hwnd, timeout_ms=timeout_ms)
    if not res.get("ok"):
        code = res.get("error") or "uia_worker_unavailable"
        status = 404 if code == "window_not_found" else 503
        log(f"uia_probe error={code} hwnd={hwnd}")
        return _p2b_error(code, res.get("detail") or "UIA 探针失败", status, req_id)

    log(f"uia_probe state={res['state']} wm_ok={res['wm_getobject_ok']} root={res['root_accessible']} hwnd={hwnd}")
    resp = {
        "ok": True,
        "hwnd": int(hwnd),
        "state": res["state"],
        "wm_getobject_ok": bool(res["wm_getobject_ok"]),
        "root_accessible": bool(res["root_accessible"]),
    }
    if "interactive_sample_count" in res:
        resp["interactive_sample_count"] = res["interactive_sample_count"]
    if res.get("elapsed_ms") is not None:
        resp["elapsed_ms"] = res["elapsed_ms"]
    if res["state"] in ("empty", "timeout", "hung_isolated"):
        resp["fallback"] = ["GET /shot?grid=1", "GET /shot?marks=1", "GET /crop"]
    return jsonify(resp), 200


@app.post("/uia/invoke")
def uia_invoke():
    """强绑定 element_ref 的 UIA InvokePattern 调用，必带 verify 防空转，严格 0 次自动重试。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    extra = set(d.keys()) - {"element_ref", "verify", "timeout_ms", "confirm_token", "request_id"}
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)
    req_id, rerr = _parse_optional_req_id(d)
    if rerr:
        return _p2b_error("bad_params", rerr, 400)

    eref, eref_err = _parse_element_ref(d.get("element_ref"))
    if eref_err:
        return _p2b_error("bad_params", eref_err, 400, req_id)
    hwnd, snap_id, rid_hash = eref

    sw, sh = _get_screen_size()
    vspec, verr = _parse_uia_verify_spec(
        d.get("verify"), ("uia_state", "region_diff", "auto"), None, True, sw, sh
    )
    if verr:
        return _p2b_error("bad_params", verr, 400, req_id)

    timeout_ms = d.get("timeout_ms", UIA_ACTION_DEFAULT_TIMEOUT_MS)
    if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not (UIA_ACTION_MIN_TIMEOUT_MS <= timeout_ms <= UIA_ACTION_MAX_TIMEOUT_MS):
        return _p2b_error("bad_params", f"timeout_ms 必须是 {UIA_ACTION_MIN_TIMEOUT_MS}-{UIA_ACTION_MAX_TIMEOUT_MS} 的整数", 400, req_id)

    ctok = d.get("confirm_token")
    if ctok is not None:
        if not isinstance(ctok, str) or not ctok.strip() or len(ctok) > 128:
            return _p2b_error("bad_params", "confirm_token 必须是非空字符串（<=128）", 400, req_id)
        ok_tok, terr = CONFIRM_STORE.verify_and_consume_token(
            ctok.strip(), "uia_invoke", {"hwnd": hwnd, "snapshot_id": snap_id, "runtime_id_hash": rid_hash}, f"hwnd:{hwnd}"
        )
        if not ok_tok:
            return _p2b_error(terr[0], terr[1], terr[2], req_id)

    if not _user32.IsWindow(hwnd):
        UIA_SNAPSHOT_STORE.invalidate_hwnd(hwnd)
        return _p2b_error("window_not_found", f"目标窗口不存在: {hwnd}", 404, req_id)

    snap_entry, serr = UIA_SNAPSHOT_STORE.validate_ref(
        hwnd, snap_id, rid_hash, scroll_epoch=d["element_ref"].get("scroll_epoch")
    )
    if serr:
        log(f"uia_invoke stale_element_ref hwnd={hwnd}")
        return _p2b_error(serr[0], serr[1], 409, req_id)

    cur_fg = int(_user32.GetForegroundWindow() or 0)
    if cur_fg != hwnd:
        log(f"uia_invoke foreground_lost hwnd={hwnd} fg={cur_fg}")
        return _p2b_error("foreground_lost", "目标窗口不在前台，拒绝执行 UIA invoke", 409, req_id)

    diff_rect_px = vspec["diff_region_px"]
    if diff_rect_px is None and vspec["mode"] in ("region_diff", "auto"):
        diff_rect_px = _clamp_rect_px(snap_entry["meta"]["rect_px"], sw, sh, pad=4)

    before_img = None
    with action_slot() as got:
        if not got:
            return _p2b_error("state_conflict", "上一个操作尚未完成", 409, req_id)
        if int(_user32.GetForegroundWindow() or 0) != hwnd:
            return _p2b_error("foreground_lost", "执行前窗口失焦，已中止", 409, req_id)
        if diff_rect_px is not None:
            before_img, _ = _grab_region_safe(diff_rect_px)
        ires = UIA_WORKER.invoke(
            hwnd=hwnd,
            runtime_id_hash=rid_hash,
            timeout_ms=timeout_ms,
            max_depth=snap_entry["max_depth"],
        )
        if not ires.get("ok"):
            if before_img is not None:
                del before_img
            code = ires.get("error") or "uia_worker_restarting"
            status_map = {
                "window_not_found": 404,
                "stale_element_ref": 409,
                "pattern_unsupported": 422,
                "uia_timeout": 408,
                "uia_worker_restarting": 503,
            }
            status = status_map.get(code, 503)
            log(f"uia_invoke failed error={code} retries=0")
            return _p2b_error(code, ires.get("detail") or "UIA invoke 失败（未自动重试）", status, req_id)

        msg = ires["msg"]
        # 预留短暂重绘窗口再抓取 diff 帧
        if diff_rect_px is not None and vspec["mode"] in ("region_diff", "auto"):
            time.sleep(0.08)

    mode = vspec["mode"]
    state_ok = False
    diff_ratio = None
    verify_method = None

    if mode in ("uia_state", "auto"):
        state_ok = _check_uia_state_change(
            msg.get("before_state") or {},
            msg.get("after_state") or {},
            bool(msg.get("vanished", False)),
            vspec["state_eq"],
        )
        if state_ok:
            verify_method = "uia_state"

    if (not state_ok) and mode in ("region_diff", "auto"):
        if before_img is not None and diff_rect_px is not None:
            after_img, gerr = _grab_region_safe(diff_rect_px)
            if after_img is not None:
                dres = _compute_region_diff(before_img, after_img, diff_rect_px, [], vspec["threshold"])
                del after_img
                diff_ratio = dres.get("diff_ratio")
                if dres.get("ok"):
                    verify_method = "region_diff"
    if before_img is not None:
        del before_img

    if verify_method is None:
        UIA_WORKER.noop_detected_count += 1
        extra_noop = {}
        if diff_ratio is not None:
            extra_noop["diff_ratio"] = diff_ratio
        log(f"uia_invoke noop_detected mode={mode} diff_ratio={diff_ratio} retries=0")
        return _p2b_error(
            "noop_detected",
            "Invoke 已调用但未检测到状态或区域像素变化（0 次重试）；建议降级 GET /shot?marks=1 + /click_mark",
            422,
            req_id,
            **extra_noop,
        )

    resp = {
        "ok": True,
        "applied": True,
        "verify_passed": True,
        "verify_method": verify_method,
    }
    if diff_ratio is not None:
        resp["diff_ratio"] = diff_ratio
    log(f"uia_invoke ok method={verify_method} diff_ratio={diff_ratio} retries=0")
    return jsonify(resp), 200


@app.post("/uia/set_value")
def uia_set_value():
    """强绑定 element_ref 的 UIA ValuePattern.SetValue()；密码框 403 硬拒，严禁记录 value 明文，0 次重试。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    extra = set(d.keys()) - {"element_ref", "value", "verify", "timeout_ms", "request_id"}
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)
    req_id, rerr = _parse_optional_req_id(d)
    if rerr:
        return _p2b_error("bad_params", rerr, 400)

    eref, eref_err = _parse_element_ref(d.get("element_ref"))
    if eref_err:
        return _p2b_error("bad_params", eref_err, 400, req_id)
    hwnd, snap_id, rid_hash = eref

    if "value" not in d or not isinstance(d["value"], str):
        return _p2b_error("bad_params", "value 必填且必须是字符串", 400, req_id)
    value = d["value"]
    if len(value) > UIA_SET_VALUE_MAX_LEN:
        return _p2b_error("bad_params", f"value 长度超过上限 {UIA_SET_VALUE_MAX_LEN}", 400, req_id)

    sw, sh = _get_screen_size()
    vspec, verr = _parse_uia_verify_spec(
        d.get("verify"), ("value_eq", "region_diff", "auto"), "value_eq", False, sw, sh
    )
    if verr:
        return _p2b_error("bad_params", verr, 400, req_id)

    timeout_ms = d.get("timeout_ms", UIA_ACTION_DEFAULT_TIMEOUT_MS)
    if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not (UIA_ACTION_MIN_TIMEOUT_MS <= timeout_ms <= UIA_ACTION_MAX_TIMEOUT_MS):
        return _p2b_error("bad_params", f"timeout_ms 必须是 {UIA_ACTION_MIN_TIMEOUT_MS}-{UIA_ACTION_MAX_TIMEOUT_MS} 的整数", 400, req_id)

    if not _user32.IsWindow(hwnd):
        UIA_SNAPSHOT_STORE.invalidate_hwnd(hwnd)
        return _p2b_error("window_not_found", f"目标窗口不存在: {hwnd}", 404, req_id)

    snap_entry, serr = UIA_SNAPSHOT_STORE.validate_ref(
        hwnd, snap_id, rid_hash, scroll_epoch=d["element_ref"].get("scroll_epoch")
    )
    if serr:
        log(f"uia_set_value stale_element_ref hwnd={hwnd}")
        return _p2b_error(serr[0], serr[1], 409, req_id)

    cur_fg = int(_user32.GetForegroundWindow() or 0)
    if cur_fg != hwnd:
        log(f"uia_set_value foreground_lost hwnd={hwnd} fg={cur_fg}")
        return _p2b_error("foreground_lost", "目标窗口不在前台，拒绝执行 UIA set_value", 409, req_id)

    diff_rect_px = vspec["diff_region_px"]
    if diff_rect_px is None and vspec["mode"] in ("region_diff", "auto"):
        diff_rect_px = _clamp_rect_px(snap_entry["meta"]["rect_px"], sw, sh, pad=4)

    before_img = None
    with action_slot() as got:
        if not got:
            return _p2b_error("state_conflict", "上一个操作尚未完成", 409, req_id)
        if int(_user32.GetForegroundWindow() or 0) != hwnd:
            return _p2b_error("foreground_lost", "执行前窗口失焦，已中止", 409, req_id)
        if diff_rect_px is not None:
            before_img, _ = _grab_region_safe(diff_rect_px)
        sres = UIA_WORKER.set_value(
            hwnd=hwnd,
            runtime_id_hash=rid_hash,
            value=value,
            timeout_ms=timeout_ms,
            max_depth=snap_entry["max_depth"],
        )
        if not sres.get("ok"):
            if before_img is not None:
                del before_img
            code = sres.get("error") or "uia_worker_restarting"
            if code == "password_field_blocked":
                UIA_WORKER.password_blocked_count += 1
            status_map = {
                "window_not_found": 404,
                "stale_element_ref": 409,
                "password_field_blocked": 403,
                "pattern_unsupported": 422,
                "value_readonly": 422,
                "uia_timeout": 408,
                "uia_worker_restarting": 503,
            }
            status = status_map.get(code, 503)
            log(f"uia_set_value failed error={code} len={len(value)} retries=0")
            return _p2b_error(code, sres.get("detail") or "UIA set_value 失败（未自动重试）", status, req_id)

        msg = sres["msg"]
        if diff_rect_px is not None and vspec["mode"] in ("region_diff", "auto"):
            time.sleep(0.08)

    mode = vspec["mode"]
    value_matched = bool(msg.get("value_matched", False))
    verify_passed = False
    diff_ratio = None
    verify_method = None

    if mode in ("value_eq", "auto") and value_matched:
        verify_passed = True
        verify_method = "value_eq"

    if (not verify_passed) and mode in ("region_diff", "auto"):
        if before_img is not None and diff_rect_px is not None:
            after_img, _ = _grab_region_safe(diff_rect_px)
            if after_img is not None:
                dres = _compute_region_diff(before_img, after_img, diff_rect_px, [], vspec["threshold"])
                del after_img
                diff_ratio = dres.get("diff_ratio")
                if dres.get("ok"):
                    verify_passed = True
                    verify_method = "region_diff"
    if before_img is not None:
        del before_img

    if not verify_passed:
        UIA_WORKER.noop_detected_count += 1
        extra_noop = {
            "value_matched": value_matched,
            "expected_len": int(msg.get("expected_len", len(value))),
            "actual_len": int(msg.get("actual_len", -1)),
        }
        if diff_ratio is not None:
            extra_noop["diff_ratio"] = diff_ratio
        log(f"uia_set_value noop_detected mode={mode} matched={value_matched} len={len(value)} retries=0")
        return _p2b_error(
            "noop_detected",
            "SetValue 已调用但回读校验未通过（0 次重试）；可降级点击聚焦后走 /clipboard/formats + /paste（密码框严禁降级）",
            422,
            req_id,
            **extra_noop,
        )

    resp = {
        "ok": True,
        "applied": True,
        "verify_passed": True,
        "value_matched": value_matched,
        "verify_method": verify_method,
    }
    if diff_ratio is not None:
        resp["diff_ratio"] = diff_ratio
    log(f"uia_set_value ok method={verify_method} matched={value_matched} len={len(value)} retries=0")
    return jsonify(resp), 200


def _evict_batch_cache_locked(now: float) -> None:
    expired = [rid for rid, ent in _batch_cache.items() if not ent["in_flight"] and now - ent["ts"] > BATCH_DEDUP_TTL_S]
    for rid in expired:
        _batch_cache.pop(rid, None)
    if len(_batch_cache) >= BATCH_DEDUP_MAX:
        finished = [(rid, ent.get("last_access", ent["ts"])) for rid, ent in _batch_cache.items() if not ent["in_flight"]]
        finished.sort(key=lambda kv: kv[1])
        for rid, _ in finished[: max(1, len(_batch_cache) - BATCH_DEDUP_MAX + 1)]:
            _batch_cache.pop(rid, None)


def _canonical_batch_payload_sha256(d: dict) -> str:
    canonical = json.dumps(d, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_batch_step(idx: int, step, sw: int, sh: int, default_step_timeout_s: float):
    """全批预校验：任一步含危险动作/confirm_token/非法参数则整批拒绝（0 步执行）。"""
    if not isinstance(step, dict):
        return None, ("bad_params", f"步骤 {idx} 必须是对象", 400)
    action = step.get("action")
    if not isinstance(action, str) or not action.strip():
        return None, ("bad_params", f"步骤 {idx} 缺少 action", 400)
    action = action.strip().lower()
    if action in BATCH_DANGEROUS_ACTIONS or "confirm_token" in step:
        return None, ("batch_dangerous_action_forbidden", f"步骤 {idx} 含受控/危险动作 '{action}'，整批拒绝（禁绕过单步 confirm_token）", 403)
    if action not in ("activate_window", "click", "scroll", "type", "key", "wait", "invoke", "set_value"):
        return None, ("bad_params", f"步骤 {idx} 不支持的 action: {action}", 400)

    step_timeout = step.get("timeout_s", default_step_timeout_s)
    if not is_number(step_timeout) or not (0.2 <= float(step_timeout) <= BATCH_STEP_TIMEOUT_MAX_S):
        return None, ("bad_params", f"步骤 {idx} timeout_s 必须在 0.2-{BATCH_STEP_TIMEOUT_MAX_S} 之间", 400)
    plan = {"action": action, "timeout_s": float(step_timeout)}

    def _parse_step_verify(raw_v, def_reg):
        if raw_v is None:
            return None, None
        if _is_anchor_verify_spec(raw_v):
            return ("anchor", _validate_anchor_verify_spec(raw_v, def_reg, sw, sh, is_scroll=False)), None
        return ("legacy", _validate_verify_spec(raw_v, def_reg, sw, sh)), None

    if action == "activate_window":
        has_h = "handle" in step and step["handle"] is not None
        has_t = "title_contains" in step and step["title_contains"] is not None
        if has_h == has_t:
            return None, ("bad_params", f"步骤 {idx} activate_window 必须且只能传 handle 或 title_contains 之一", 400)
        if has_h:
            h = step["handle"]
            if not isinstance(h, int) or isinstance(h, bool) or h <= 0:
                return None, ("bad_params", f"步骤 {idx} handle 必须是正整数", 400)
            plan["handle"] = h
        else:
            tc = step["title_contains"]
            if not isinstance(tc, str) or not tc.strip() or len(tc) > MAX_TITLE_QUERY_LEN:
                return None, ("bad_params", f"步骤 {idx} title_contains 非法", 400)
            plan["title_contains"] = tc.strip()
        return plan, None

    if action == "invoke":
        eref, eerr = _parse_element_ref(step.get("element_ref"))
        if eerr:
            return None, ("bad_params", f"步骤 {idx}: {eerr}", 400)
        plan["element_ref"] = eref
        if step.get("verify") is not None:
            try:
                vobj, _ = _parse_step_verify(step.get("verify"), None)
            except ValueError as e:
                return None, ("bad_params", f"步骤 {idx}: {e}", 400)
            plan["verify_pair"] = vobj
        return plan, None

    if action == "set_value":
        eref, eerr = _parse_element_ref(step.get("element_ref"))
        if eerr:
            return None, ("bad_params", f"步骤 {idx}: {eerr}", 400)
        val = step.get("value")
        if not isinstance(val, str) or len(val) > UIA_SET_VALUE_MAX_LEN:
            return None, ("bad_params", f"步骤 {idx} value 必填且长度 <= {UIA_SET_VALUE_MAX_LEN}", 400)
        plan["element_ref"] = eref
        plan["value"] = val
        return plan, None

    if action == "click":
        try:
            px, py = to_pixel(step.get("x"), step.get("y"))
            btn = step.get("button", "left")
            if btn not in ("left", "right", "middle"):
                raise ValueError("button 不合法")
            dbl = step.get("double", False)
            if not isinstance(dbl, bool):
                raise ValueError("double 必须是布尔值")
            vpair, _ = _parse_step_verify(step.get("verify"), _default_region_for_point(px, py, sw, sh))
        except ValueError as e:
            return None, ("bad_params", f"步骤 {idx}: {e}", 400)
        plan.update({"px": px, "py": py, "button": btn, "clicks": 2 if dbl else 1, "verify_pair": vpair})
        return plan, None

    if action == "scroll":
        amount = step.get("amount", 0)
        if not isinstance(amount, int) or isinstance(amount, bool) or not (-20 <= amount <= 20):
            return None, ("bad_params", f"步骤 {idx} amount 必须是 -20 到 20 的整数", 400)
        if ("x" in step) ^ ("y" in step):
            return None, ("bad_params", f"步骤 {idx} x 和 y 必须同时提供", 400)
        pos = None
        try:
            if "x" in step and "y" in step:
                pos = to_pixel(step["x"], step["y"])
            def_reg = _default_region_for_point(pos[0], pos[1], sw, sh) if pos else _default_region_for_fg(sw, sh)
            raw_sv = step.get("verify")
            if raw_sv is None and any(k in step for k in ("anchor_region", "anchor_threshold", "max_drift_threshold")):
                raw_sv = {}
                for k in ("anchor_region", "anchor_threshold", "max_drift_threshold"):
                    if k in step:
                        raw_sv[k] = step[k]
            vpair, _ = _parse_step_verify(raw_sv, def_reg)
        except ValueError as e:
            return None, ("bad_params", f"步骤 {idx}: {e}", 400)
        plan.update({"amount": amount, "pos": pos, "verify_pair": vpair})
        return plan, None

    if action == "type":
        text = step.get("text", "")
        if not isinstance(text, str) or not text:
            return None, ("bad_params", f"步骤 {idx} text 为空", 400)
        if len(text) > MAX_TYPE_LEN:
            return None, ("bad_params", f"步骤 {idx} text 超过 {MAX_TYPE_LEN} 字符上限", 400)
        if any(unicodedata.category(c) in ("Cc", "Cs") or c in ("\u2028", "\u2029") for c in text):
            return None, ("bad_params", f"步骤 {idx} text 含控制字符或非法字符", 400)
        try:
            vpair, _ = _parse_step_verify(step.get("verify"), _default_region_for_fg(sw, sh))
        except ValueError as e:
            return None, ("bad_params", f"步骤 {idx}: {e}", 400)
        plan.update({"text": text, "verify_pair": vpair})
        return plan, None

    if action == "key":
        if "keys" in step:
            keys = step["keys"]
        elif step.get("key"):
            keys = [step["key"]]
        else:
            keys = []
        tier, norm_keys, err = _classify_and_validate_keys(keys)
        if tier == "hard_blocked":
            return None, ("batch_dangerous_action_forbidden", f"步骤 {idx} 含高危组合键，整批拒绝", 403)
        if tier == "controlled_confirm":
            return None, ("batch_dangerous_action_forbidden", f"步骤 {idx} 含受控组合键（需两阶段确认），整批拒绝", 403)
        if tier == "invalid":
            return None, (err[0], f"步骤 {idx} {err[1]}", err[2])
        try:
            vpair, _ = _parse_step_verify(step.get("verify"), _default_region_for_fg(sw, sh))
        except ValueError as e:
            return None, ("bad_params", f"步骤 {idx}: {e}", 400)
        plan.update({"keys": norm_keys, "verify_pair": vpair})
        return plan, None

    # action == "wait"（简化版，仅 4 种平铺条件；text_appears 明确报 not_supported）
    cond = step.get("condition")
    if cond == "text_appears":
        return None, ("not_supported", f"步骤 {idx} wait.text_appears 依赖 OCR（P1b 未安装）", 200)
    if cond not in BATCH_WAIT_CONDITIONS:
        return None, ("bad_params", f"步骤 {idx} wait.condition 仅支持 {sorted(BATCH_WAIT_CONDITIONS)}", 400)
    if cond in ("window_appears", "window_disappears"):
        tc = step.get("title_contains")
        if not isinstance(tc, str) or not tc.strip() or len(tc) > MAX_TITLE_QUERY_LEN:
            return None, ("bad_params", f"步骤 {idx} wait.{cond} 需要非空 title_contains", 400)
        plan.update({"condition": cond, "title_contains": tc.strip()})
    elif cond == "element_appears":
        role = step.get("role")
        name = step.get("name")
        name_contains = step.get("name_contains")
        if role is not None and (not isinstance(role, str) or not role.strip()):
            return None, ("bad_params", f"步骤 {idx} role 非法", 400)
        if name is not None and not isinstance(name, str):
            return None, ("bad_params", f"步骤 {idx} name 非法", 400)
        if name_contains is not None and (not isinstance(name_contains, str) or not name_contains.strip()):
            return None, ("bad_params", f"步骤 {idx} name_contains 非法", 400)
        if not (role or name is not None or name_contains):
            return None, ("bad_params", f"步骤 {idx} element_appears 至少需 role/name/name_contains 之一", 400)
        max_depth = step.get("max_depth", UIA_DEFAULT_MAX_DEPTH)
        if not isinstance(max_depth, int) or isinstance(max_depth, bool) or not (1 <= max_depth <= UIA_MAX_DEPTH):
            return None, ("bad_params", f"步骤 {idx} max_depth 必须在 1-{UIA_MAX_DEPTH} 之间", 400)
        plan.update({
            "condition": cond,
            "window": step.get("window"),
            "role": role.strip().lower() if role else None,
            "name": name,
            "name_contains": name_contains.strip().lower() if name_contains else None,
            "max_depth": max_depth,
        })
    else:  # screen_stable
        try:
            reg_px = _norm_rect_to_px(step["region"], sw, sh) if step.get("region") is not None else _default_region_for_fg(sw, sh)
        except ValueError as e:
            return None, ("bad_params", f"步骤 {idx}: {e}", 400)
        if reg_px is None:
            return None, ("bad_params", f"步骤 {idx} screen_stable 需要 region", 400)
        stable_ms = step.get("stable_ms", 300)
        if not isinstance(stable_ms, int) or isinstance(stable_ms, bool) or not (100 <= stable_ms <= 2000):
            return None, ("bad_params", f"步骤 {idx} stable_ms 必须在 100-2000 之间", 400)
        thr = step.get("threshold", DIFF_DEFAULT_THRESHOLD)
        if not is_number(thr) or not (0 < float(thr) <= 1.0):
            return None, ("bad_params", f"步骤 {idx} threshold 必须在 (0, 1] 之间", 400)
        plan.update({"condition": cond, "region_px": reg_px, "stable_ms": stable_ms, "threshold": float(thr)})
    return plan, None


def _run_wait_step(plan: dict, deadline: float, sw: int, sh: int) -> tuple:
    cond = plan["condition"]
    if cond in ("window_appears", "window_disappears"):
        needle = plan["title_contains"].lower()
        while True:
            wins = _enumerate_windows()
            matched = next((w for w in wins if needle in w["title"].lower()), None)
            if (cond == "window_appears" and matched is not None) or (cond == "window_disappears" and matched is None):
                return True, {"condition": cond, "matched_handle": matched["handle"] if matched else None}
            if time.monotonic() >= deadline:
                return False, {"condition": cond, "error": "wait_timeout"}
            time.sleep(0.1)

    if cond == "element_appears":
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False, {"condition": cond, "error": "wait_timeout"}
            try:
                win_info, _ = _resolve_target_window(plan.get("window"))
            except ValueError:
                win_info = None
            if win_info is not None:
                qres = UIA_WORKER.query_elements(
                    hwnd=win_info["handle"],
                    sw=sw,
                    sh=sh,
                    role=plan.get("role"),
                    name_contains=plan.get("name_contains") or (plan.get("name") if plan.get("name") else None),
                    max_depth=plan["max_depth"],
                    limit=UIA_DEFAULT_LIMIT,
                    timeout_s=min(2.0, max(0.2, rem)),
                )
                matches = qres.get("elements", [])
                if plan.get("name") is not None:
                    matches = [m for m in matches if m.get("name") == plan["name"]]
                if matches:
                    return True, {"condition": cond, "matched_count": len(matches), "element_sample": {"role": matches[0]["role"], "name": matches[0]["name"], "x": matches[0]["x"], "y": matches[0]["y"]}}
            if time.monotonic() >= deadline:
                return False, {"condition": cond, "error": "wait_timeout"}
            time.sleep(0.15)

    # screen_stable
    reg = tuple(plan["region_px"])
    try:
        prev = ImageGrab.grab(bbox=reg).convert("RGB")
    except OSError as e:
        return False, {"condition": cond, "error": "capture_failed", "detail": str(e)}
    stable_since = None
    while True:
        time.sleep(0.12)
        try:
            cur = ImageGrab.grab(bbox=reg).convert("RGB")
        except OSError as e:
            del prev
            return False, {"condition": cond, "error": "capture_failed", "detail": str(e)}
        d = _compute_region_diff(prev, cur, list(reg), [], plan["threshold"])
        del prev
        prev = cur
        if not d["ok"]:  # diff_ratio <= threshold 表示画面稳定
            if stable_since is None:
                stable_since = time.monotonic()
            if (time.monotonic() - stable_since) * 1000.0 >= plan["stable_ms"]:
                del prev
                return True, {"condition": cond, "diff_ratio": d["diff_ratio"]}
        else:
            stable_since = None
        if time.monotonic() >= deadline:
            del prev
            return False, {"condition": cond, "error": "wait_timeout"}


def _with_input_release_guard(fn):
    def _wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        finally:
            _release_held_inputs()
    _wrapped.__name__ = fn.__name__
    return _wrapped


@app.post("/batch")
@_with_input_release_guard
def batch():
    """批量收口（P2d）：幂等重放/冲突隔离 + 模态弹窗拦截 + 虚拟列表跨滚失效 + 局部锚点 verify + 键鼠释放兜底。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    req_id = d.get("request_id")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        return _p2b_error("bad_params", "request_id 必填（1-128 字符）", 400)
    req_id = req_id.strip()

    steps = d.get("steps")
    if not isinstance(steps, list) or not (1 <= len(steps) <= BATCH_MAX_STEPS):
        return _p2b_error("bad_params", f"steps 必须是 1-{BATCH_MAX_STEPS} 项的列表", 400, req_id)
    total_timeout = d.get("timeout_s", BATCH_TOTAL_TIMEOUT_DEFAULT_S)
    if not is_number(total_timeout) or not (1.0 <= float(total_timeout) <= BATCH_TOTAL_TIMEOUT_MAX_S):
        return _p2b_error("bad_params", f"timeout_s 必须在 1.0-{BATCH_TOTAL_TIMEOUT_MAX_S} 秒之间", 400, req_id)
    total_timeout = float(total_timeout)

    step_timeout_ms = d.get("step_timeout_ms", BATCH_STEP_TIMEOUT_DEFAULT_MS)
    if not isinstance(step_timeout_ms, int) or isinstance(step_timeout_ms, bool) or not (BATCH_STEP_TIMEOUT_MIN_MS <= step_timeout_ms <= BATCH_STEP_TIMEOUT_MAX_MS):
        return _p2b_error("bad_params", f"step_timeout_ms 必须是 {BATCH_STEP_TIMEOUT_MIN_MS}-{BATCH_STEP_TIMEOUT_MAX_MS} 的整数", 400, req_id)
    default_step_timeout_s = step_timeout_ms / 1000.0

    abort_on_modal = d.get("abort_on_modal", True)
    summary_only = d.get("summary_only", False)
    if not isinstance(abort_on_modal, bool) or not isinstance(summary_only, bool):
        return _p2b_error("bad_params", "abort_on_modal 与 summary_only 必须是布尔值", 400, req_id)

    rebind_policy = d.get("rebind_policy", "fail")
    if rebind_policy not in ("fail", "window_only"):
        return _p2b_error("bad_params", "rebind_policy 仅支持 'fail' 或 'window_only'", 400, req_id)

    target_hwnd = d.get("target_hwnd")
    if target_hwnd is not None:
        if not isinstance(target_hwnd, int) or isinstance(target_hwnd, bool) or target_hwnd <= 0 or not _user32.IsWindow(target_hwnd):
            return _p2b_error("bad_params", "target_hwnd 非法或窗口不存在", 400, req_id)

    payload_sha = _canonical_batch_payload_sha256(d)

    # 1. request_id 幂等重放与冲突隔离（LRU 256 / TTL 300s）
    now = time.monotonic()
    with _batch_lock:
        _evict_batch_cache_locked(now)
        existing = _batch_cache.get(req_id)
        if existing is not None:
            if existing["in_flight"]:
                return _p2b_error("batch_in_progress", "相同 request_id 正在执行中，请勿重复提交", 409, req_id)
            if existing.get("payload_sha256") != payload_sha:
                _P2D_STATS["request_id_conflict"] += 1
                log("batch request_id_conflict")
                return _p2b_error("request_id_conflict", "相同 request_id 的请求参数哈希不一致，拒绝重复使用", 409, req_id)
            existing["last_access"] = now
            cached = dict(existing["resp"])
            cached["idempotent_replay"] = True
            cached["deduplicated"] = True
            _P2D_STATS["idempotent_replay"] += 1
            log(f"batch idempotent_replay steps={len(cached.get('step_summaries', []))}")
            return jsonify(cached), existing["status"]
        _batch_cache[req_id] = {
            "ts": now,
            "last_access": now,
            "payload_sha256": payload_sha,
            "in_flight": True,
            "resp": None,
            "status": 200,
        }

    def _to_step_summary(row: dict) -> dict:
        s = {
            "index": row.get("index", row.get("step")),
            "action": row.get("action"),
            "ok": bool(row.get("ok")),
        }
        if "error" in row and row["error"] is not None:
            s["error"] = row["error"]
        if "diff_ratio" in row and row["diff_ratio"] is not None:
            s["diff_ratio"] = row["diff_ratio"]
        if "anchor_matched" in row and row["anchor_matched"] is not None:
            s["anchor_matched"] = row["anchor_matched"]
        return s

    def _finish(resp_obj: dict, http_status: int = 200, modal_hwnd=None, release_inputs: bool = False):
        if release_inputs or (not resp_obj.get("ok", False)):
            _release_held_inputs()
        raw_steps = resp_obj.pop("steps", [])
        summaries = [_to_step_summary(r) for r in raw_steps]
        out_obj = dict(resp_obj)
        out_obj["request_id"] = req_id
        out_obj["idempotent_replay"] = False
        out_obj["deduplicated"] = False
        out_obj["rollback_performed"] = False
        out_obj["retryable"] = False
        out_obj["step_summaries"] = summaries
        out_obj["steps"] = summaries if summary_only else raw_steps
        if modal_hwnd is not None:
            out_obj["modal_hwnd"] = int(modal_hwnd)
        if not out_obj.get("ok") and "message" not in out_obj:
            out_obj["message"] = out_obj.get("detail", out_obj.get("error", "batch_failed"))
        with _batch_lock:
            _batch_cache[req_id] = {
                "ts": time.monotonic(),
                "last_access": time.monotonic(),
                "payload_sha256": payload_sha,
                "in_flight": False,
                "resp": dict(out_obj),
                "status": http_status,
            }
        return jsonify(out_obj), http_status

    # 2. 整批预校验（任一步含危险动作/confirm_token/非法参数 -> 0 步执行整批拒绝）
    sw, sh = _get_screen_size()
    plans = []
    for idx, step in enumerate(steps):
        p, perr = _validate_batch_step(idx, step, sw, sh, default_step_timeout_s)
        if perr:
            log(f"batch rejected step={idx} err={perr[0]}")
            return _finish({"ok": False, "error": perr[0], "detail": perr[1], "message": perr[1], "completed": 0, "failed_at": idx, "steps": []}, perr[2])
        plans.append(p)

    # 3. 顺序执行（外层 @_with_input_release_guard 确保任何异常/失焦/超时/断连都必释放键鼠）
    expected_hwnd = int(target_hwnd) if target_hwnd is not None else int(_user32.GetForegroundWindow() or 0)
    batch_deadline = time.monotonic() + total_timeout
    executed = []
    scrolled_hwnds = set()

    for idx, p in enumerate(plans):
        rem_total = batch_deadline - time.monotonic()
        if rem_total <= 0:
            log(f"batch step_timeout at step={idx}")
            return _finish({
                "ok": False,
                "error": "step_timeout",
                "detail": f"总时长达到上限（{total_timeout:.1f}s），已停止后续步骤",
                "completed": idx,
                "failed_at": idx,
                "steps": executed,
            }, 408)

        t0 = time.monotonic()
        action = p["action"]
        step_deadline = min(batch_deadline, t0 + p["timeout_s"])

        # 非 activate_window 的输入/控件动作：先检原生模态弹窗，再检前台 hwnd
        if action in ("click", "scroll", "type", "key", "invoke", "set_value"):
            if abort_on_modal and expected_hwnd:
                is_modal, m_hwnd, m_reason = _detect_modal_popup(expected_hwnd)
                if is_modal:
                    _P2D_STATS["modal_intercepted"] += 1
                    executed.append({
                        "index": idx, "step": idx, "action": action, "ok": False,
                        "error": "modal_intercepted", "modal_hwnd": m_hwnd,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    })
                    log(f"batch modal_intercepted step={idx} reason={m_reason} modal_hwnd={m_hwnd}")
                    return _finish({
                        "ok": False,
                        "error": "modal_intercepted",
                        "detail": f"检测到原生模态弹窗拦截（{m_reason}），已立即停步",
                        "completed": idx,
                        "failed_at": idx,
                        "steps": executed,
                    }, 409, modal_hwnd=m_hwnd)
            cur_fg = int(_user32.GetForegroundWindow() or 0)
            if expected_hwnd and cur_fg != expected_hwnd:
                executed.append({
                    "index": idx, "step": idx, "action": action, "ok": False,
                    "error": "foreground_lost", "expected_hwnd": expected_hwnd, "actual_hwnd": cur_fg,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                })
                log(f"batch foreground_lost at step={idx}")
                return _finish({
                    "ok": False,
                    "error": "foreground_lost",
                    "detail": "前台窗口已变化，默认不抢回焦点，已停止后续步骤",
                    "completed": idx,
                    "failed_at": idx,
                    "expected_hwnd": expected_hwnd,
                    "actual_hwnd": cur_fg,
                    "steps": executed,
                }, 409)

        if action == "activate_window":
            if "handle" in p:
                tgt = p["handle"]
                if not _user32.IsWindow(tgt):
                    executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "window_not_found", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    return _finish({"ok": False, "error": "window_not_found", "detail": f"窗口句柄不存在: {tgt}", "completed": idx, "failed_at": idx, "steps": executed}, 404)
            else:
                nl = p["title_contains"].lower()
                ms = [w for w in _enumerate_windows() if nl in w["title"].lower()]
                if not ms:
                    executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "window_not_found", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    return _finish({"ok": False, "error": "window_not_found", "detail": "未找到匹配窗口", "completed": idx, "failed_at": idx, "steps": executed}, 404)
                ms.sort(key=lambda w: (w["minimized"], not w["foreground"]))
                tgt = ms[0]["handle"]
            with action_slot() as got:
                if not got:
                    executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "busy", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    return _finish({"ok": False, "error": "busy", "detail": "上一个操作还没完成", "completed": idx, "failed_at": idx, "steps": executed}, 409)
                ok_act, cur_fg = _activate_window_win32(tgt, min(ACTIVATE_TIMEOUT_S, max(0.2, step_deadline - time.monotonic())))
            if not ok_act:
                executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "foreground_required", "foreground_handle": cur_fg, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                return _finish({"ok": False, "error": "foreground_required", "detail": "无法将目标窗口置于前台", "completed": idx, "failed_at": idx, "steps": executed}, 409)
            expected_hwnd = int(tgt)
            executed.append({"index": idx, "step": idx, "action": action, "ok": True, "handle": expected_hwnd, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
            continue

        if action == "wait":
            ok_w, winfo = _run_wait_step(p, step_deadline, sw, sh)
            winfo["index"] = idx
            winfo["step"] = idx
            winfo["action"] = action
            winfo["ok"] = ok_w
            winfo["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
            executed.append(winfo)
            if not ok_w:
                err_c = winfo.get("error", "step_timeout")
                http_c = 408 if err_c in ("wait_timeout", "step_timeout") else 422
                return _finish({"ok": False, "error": "step_timeout" if http_c == 408 else err_c, "detail": f"步骤 {idx} 等待条件未满足", "completed": idx, "failed_at": idx, "steps": executed}, http_c)
            continue

        # 强绑定 UIA 动作（invoke / set_value）：严格校验跨滚动失活与快照三元组
        if action in ("invoke", "set_value"):
            eh, snap_id, rid_hash = p["element_ref"]
            if (eh in scrolled_hwnds) and rebind_policy == "fail":
                executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "stale_element_ref", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                log(f"batch stale_element_ref after_scroll step={idx}")
                return _finish({"ok": False, "error": "stale_element_ref", "detail": "滚动/重绘后禁止复用旧 element_ref，请重调 GET /elements", "completed": idx, "failed_at": idx, "steps": executed}, 409)
            snap_entry, serr = UIA_SNAPSHOT_STORE.validate_ref(
                eh, snap_id, rid_hash, scroll_epoch=p["element_ref"].get("scroll_epoch")
            )
            if serr:
                executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "stale_element_ref", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                log(f"batch stale_element_ref step={idx}")
                return _finish({"ok": False, "error": "stale_element_ref", "detail": serr[1], "completed": idx, "failed_at": idx, "steps": executed}, 409)
            act_to_ms = max(UIA_ACTION_MIN_TIMEOUT_MS, min(UIA_ACTION_MAX_TIMEOUT_MS, int(p["timeout_s"] * 1000)))
            vpair = p.get("verify_pair")
            anchor_before = None
            legacy_before = None
            with action_slot() as got:
                if not got:
                    executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "busy", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    return _finish({"ok": False, "error": "busy", "detail": "上一个操作还没完成", "completed": idx, "failed_at": idx, "steps": executed}, 409)
                if vpair and vpair[0] == "anchor":
                    anchor_before, berr = _capture_anchor_before(vpair[1])
                    if berr:
                        executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "capture_failed", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                        return _finish({"ok": False, "error": "capture_failed", "detail": berr, "completed": idx, "failed_at": idx, "steps": executed}, 500)
                elif vpair and vpair[0] == "legacy" and "diff" in vpair[1]:
                    legacy_before, _ = _grab_region_safe(vpair[1]["diff"]["region_px"])
                if action == "invoke":
                    ures = UIA_WORKER.invoke(eh, rid_hash, act_to_ms, snap_entry["max_depth"])
                else:
                    ures = UIA_WORKER.set_value(eh, rid_hash, p["value"], act_to_ms, snap_entry["max_depth"])
            if not ures.get("ok"):
                _release_anchor_images(anchor_before)
                if legacy_before is not None:
                    del legacy_before
                code = ures.get("error") or "uia_worker_restarting"
                http_map = {"window_not_found": 404, "stale_element_ref": 409, "password_field_blocked": 403, "pattern_unsupported": 422, "value_readonly": 422, "uia_timeout": 408}
                if code == "password_field_blocked":
                    UIA_WORKER.password_blocked_count += 1
                executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": code, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                return _finish({"ok": False, "error": code, "detail": ures.get("detail") or f"步骤 {idx} UIA 失败", "completed": idx, "failed_at": idx, "steps": executed}, http_map.get(code, 503))

            row = {"index": idx, "step": idx, "action": action, "ok": True}
            if action == "set_value":
                row["chars"] = len(p["value"])  # 不记录明文
                if not ures["msg"].get("value_matched"):
                    UIA_WORKER.noop_detected_count += 1
                    row.update({"ok": False, "error": "verify_failed", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    executed.append(row)
                    return _finish({"ok": False, "error": "verify_failed", "detail": f"步骤 {idx} set_value 回读不匹配", "completed": idx, "failed_at": idx, "steps": executed}, 422)
            elif vpair and vpair[0] == "anchor":
                time.sleep(0.08)
                vres = _evaluate_anchor_after(vpair[1], anchor_before, strict_ge=True)
                row["diff_ratio"] = vres.get("diff_ratio")
                if vres.get("anchor_matched") is not None:
                    row["anchor_matched"] = vres["anchor_matched"]
                if not vres["ok"]:
                    row.update({"ok": False, "error": vres["error"], "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    executed.append(row)
                    return _finish({"ok": False, "error": vres["error"], "detail": vres["message"], "completed": idx, "failed_at": idx, "steps": executed}, 422)
            elif vpair and vpair[0] == "legacy":
                vres = _evaluate_post_verify(vpair[1], legacy_before, sw, sh)
                if legacy_before is not None:
                    del legacy_before
                row["verify"] = vres
                if not vres["ok"]:
                    row.update({"ok": False, "error": "verify_failed", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    executed.append(row)
                    return _finish({"ok": False, "error": "verify_failed", "detail": f"步骤 {idx} verify 未通过", "completed": idx, "failed_at": idx, "steps": executed}, 422)
            row["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
            executed.append(row)
            continue

        # 输入动作：click / scroll / type / key
        anchor_before = None
        legacy_before = None
        vpair = p.get("verify_pair")
        with action_slot() as got:
            if not got:
                executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "busy", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                return _finish({"ok": False, "error": "busy", "detail": "上一个操作还没完成", "completed": idx, "failed_at": idx, "steps": executed}, 409)
            if vpair and vpair[0] == "anchor":
                anchor_before, berr = _capture_anchor_before(vpair[1])
                if berr:
                    executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "capture_failed", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    return _finish({"ok": False, "error": "capture_failed", "detail": berr, "completed": idx, "failed_at": idx, "steps": executed}, 500)
            elif vpair and vpair[0] == "legacy" and "diff" in vpair[1]:
                try:
                    legacy_before = ImageGrab.grab(bbox=tuple(vpair[1]["diff"]["region_px"])).convert("RGB")
                except OSError as e:
                    executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "capture_failed", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                    return _finish({"ok": False, "error": "capture_failed", "detail": str(e), "completed": idx, "failed_at": idx, "steps": executed}, 500)
            try:
                if action == "click":
                    pyautogui.click(p["px"], p["py"], clicks=p["clicks"], button=p["button"])
                elif action == "scroll":
                    if p["pos"]:
                        pyautogui.moveTo(*p["pos"])
                    pyautogui.scroll(p["amount"] * 120)
                elif action == "type":
                    send_unicode_text(p["text"])
                elif action == "key":
                    if len(p["keys"]) == 1:
                        pyautogui.press(p["keys"][0])
                    else:
                        pyautogui.hotkey(*p["keys"])
            except Exception as e:
                _release_anchor_images(anchor_before)
                if legacy_before is not None:
                    del legacy_before
                executed.append({"index": idx, "step": idx, "action": action, "ok": False, "error": "action_failed", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)})
                return _finish({"ok": False, "error": "action_failed", "detail": str(e), "completed": idx, "failed_at": idx, "steps": executed}, 500, release_inputs=True)

            # 虚拟列表强制失活：滚动或翻页键立即使当前窗口旧 snapshot_id 失效
            if action == "scroll" or (action == "key" and any(k in BATCH_NAV_KEYS for k in p["keys"])):
                if expected_hwnd:
                    scrolled_hwnds.add(expected_hwnd)
                    UIA_SNAPSHOT_STORE.invalidate_hwnd(expected_hwnd)
                    _P2D_STATS["scroll_invalidations"] += 1

            if vpair and vpair[0] == "legacy" and vpair[1]["wait_ms"] > 0:
                time.sleep(min(vpair[1]["wait_ms"] / 1000.0, max(0.0, step_deadline - time.monotonic())))
            elif vpair and vpair[0] == "anchor":
                time.sleep(min(0.22, max(0.0, step_deadline - time.monotonic())))

        step_summary = {"index": idx, "step": idx, "action": action, "ok": True}
        if action == "type":
            step_summary["chars"] = len(p["text"])  # 不回显输入文本
        if vpair and vpair[0] == "anchor":
            vres = _evaluate_anchor_after(vpair[1], anchor_before, strict_ge=True)
            step_summary["diff_ratio"] = vres.get("diff_ratio")
            if vres.get("anchor_matched") is not None:
                step_summary["anchor_matched"] = vres["anchor_matched"]
            if not vres["ok"]:
                step_summary["ok"] = False
                step_summary["error"] = vres["error"]
                step_summary["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                executed.append(step_summary)
                log(f"batch {vres['error']} at step={idx}")
                return _finish({"ok": False, "error": vres["error"], "detail": vres["message"], "completed": idx, "failed_at": idx, "steps": executed}, 422)
        elif vpair and vpair[0] == "legacy":
            vres = _evaluate_post_verify(vpair[1], legacy_before, sw, sh)
            if legacy_before is not None:
                del legacy_before
            step_summary["verify"] = vres
            if not vres["ok"]:
                step_summary["ok"] = False
                step_summary["error"] = "verify_failed"
                step_summary["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                executed.append(step_summary)
                log(f"batch verify_failed at step={idx}")
                return _finish({"ok": False, "error": "verify_failed", "detail": f"步骤 {idx} 已执行但 verify 未通过", "completed": idx, "failed_at": idx, "steps": executed}, 422)

        step_summary["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        executed.append(step_summary)

    log(f"batch ok steps={len(executed)}")
    return _finish({"ok": True, "completed": len(executed), "failed_at": None, "steps": executed}, 200)


# ---------------------------------------------------------------------------
# P2e: POST /drag、POST /context_menu、POST /hover 三原语与统一键鼠释放兜底
# ---------------------------------------------------------------------------

def _norm_to_pixel_strict(nx, ny) -> tuple:
    """复用 P2a 单一 DPI 映射器；严格校验 [0, 1000]，越界直接抛 ValueError 绝不静默钳制。"""
    if not (is_number(nx) and is_number(ny)):
        raise ValueError("坐标必须是有限数字")
    fx = float(nx)
    fy = float(ny)
    if not (0.0 <= fx <= 1000.0 and 0.0 <= fy <= 1000.0):
        raise ValueError("坐标必须严格在 0-1000 之间（禁止越界）")
    w, h = _get_screen_size()
    px = round(fx / 1000.0 * (w - 1))
    py = round(fy / 1000.0 * (h - 1))
    return int(px), int(py)


def _norm_pair_to_pixel_strict(pair, label: str) -> tuple:
    if not isinstance(pair, list) or len(pair) != 2:
        raise ValueError(f"{label} 必须是 [x, y] 二元数字数组")
    px, py = _norm_to_pixel_strict(pair[0], pair[1])
    return (float(pair[0]), float(pair[1])), (px, py)


_RESTRICTED_TITLE_RE = re.compile(
    r"(^|\s|[\\/])(c:(\\|/|$)|system32(\\|/|$)|syswow64(\\|/|$)|program files(\s*\(x86\))?(\\|/|$)|\$recycle\.bin(\\|/|$))",
    re.IGNORECASE,
)
_RESTRICTED_WIN_DIR_RE = re.compile(
    r"(^windows$|^windows\s*[-–—]\s*(文件资源管理器|file explorer)|\\windows(\\|/|$|\s)|windows\s*\(c:\)|本地磁盘\s*\(c:\)|os\s*\(c:\))",
    re.IGNORECASE,
)


def _is_restricted_drag_target(hwnd: int, win_cls: str) -> tuple:
    """拦截指向 C:\\、Windows、System32、Program Files、回收站 的拖拽目标（不误伤 windows-for-muse）。"""
    title = (_get_window_title(hwnd) or "").strip()
    tl = title.lower()
    if any(tok in tl for tok in ("回收站", "recycle bin", "$recycle.bin")):
        return True, "recycle_bin"
    if _RESTRICTED_TITLE_RE.search(title):
        return True, "system_path_title"
    if _RESTRICTED_WIN_DIR_RE.search(title):
        return True, "windows_system_dir"
    if win_cls in DRAG_RESTRICTED_CLASSES and tl == "c:":
        return True, "system_drive_root"
    return False, None


def _snapshot_menu_popups(target_pid: int) -> set:
    """枚举当前可见的传统 Win32 菜单与 Win11 XAML 弹出层顶层窗口句柄。"""
    found = set()
    if sys.platform != "win32":
        return found

    def _cb(hwnd, _lp):
        if not hwnd or not _user32.IsWindowVisible(hwnd):
            return True
        cls = _get_window_class(hwnd)
        if cls in CTX_MENU_CLASSES:
            found.add(int(hwnd))
        elif _get_window_pid(hwnd) == target_pid and "popup" in cls.lower():
            found.add(int(hwnd))
        return True

    cb = _EnumWindowsProc(_cb)
    _user32.EnumWindows(cb, 0)
    return found


def _check_win32_menu_signal(target_hwnd: int, target_pid: int, before_popups: set) -> bool:
    """检查 GetGUIThreadInfo 菜单模式标志或新增可见菜单/XAML 弹出窗口。"""
    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    for h_chk in {int(target_hwnd), fg_hwnd}:
        if not h_chk:
            continue
        tid = _user32.GetWindowThreadProcessId(h_chk, None)
        if tid:
            gti = _GUITHREADINFO()
            gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
            if _user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
                if (gti.flags & (_GUI_INMENUMODE | _GUI_POPUPMENUMODE)) or gti.hwndMenuOwner:
                    return True
    after_popups = _snapshot_menu_popups(target_pid)
    if after_popups - before_popups:
        return True
    return False


@app.post("/drag")
def drag():
    """受控拖拽原语（P2e）：严格 0..1000 映射，资源管理器/桌面强绑 confirm_token，全程 try/finally 释放并复核。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    allowed = {"target_hwnd", "from_norm", "to_norm", "button", "steps", "hold_ms", "verify", "confirm_token", "request_id"}
    extra = set(d.keys()) - allowed
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)
    req_id, rerr = _parse_optional_req_id(d)
    if rerr:
        return _p2b_error("bad_params", rerr, 400)

    hwnd = d.get("target_hwnd")
    if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0:
        return _p2b_error("bad_params", "target_hwnd 必填且为正整数", 400, req_id)

    try:
        from_pair, (sx, sy) = _norm_pair_to_pixel_strict(d.get("from_norm"), "from_norm")
        to_pair, (ex, ey) = _norm_pair_to_pixel_strict(d.get("to_norm"), "to_norm")
    except ValueError as e:
        return _p2b_error("bad_params", str(e), 400, req_id)

    button = d.get("button", "left")
    if button not in ("left", "right"):
        return _p2b_error("bad_params", "button 仅支持 'left' 或 'right'", 400, req_id)
    steps = d.get("steps", DRAG_STEPS_DEFAULT)
    if not isinstance(steps, int) or isinstance(steps, bool) or not (DRAG_STEPS_MIN <= steps <= DRAG_STEPS_MAX):
        return _p2b_error("bad_params", f"steps 必须是 {DRAG_STEPS_MIN}-{DRAG_STEPS_MAX} 的整数", 400, req_id)
    hold_ms = d.get("hold_ms", DRAG_HOLD_DEFAULT_MS)
    if not isinstance(hold_ms, int) or isinstance(hold_ms, bool) or not (DRAG_HOLD_MIN_MS <= hold_ms <= DRAG_HOLD_MAX_MS):
        return _p2b_error("bad_params", f"hold_ms 必须是 {DRAG_HOLD_MIN_MS}-{DRAG_HOLD_MAX_MS} 的整数", 400, req_id)

    sw, sh = _get_screen_size()
    verify_spec = None
    if d.get("verify") is not None:
        vs = d["verify"]
        if not isinstance(vs, dict) or not vs:
            return _p2b_error("bad_params", "verify 必须是非空对象", 400, req_id)
        if set(vs.keys()) - {"diff_region", "threshold"}:
            return _p2b_error("bad_params", "verify 仅支持 diff_region 与 threshold", 400, req_id)
        thr = vs.get("threshold", DIFF_DEFAULT_THRESHOLD)
        if not is_number(thr) or not (0.001 <= float(thr) <= 0.5):
            return _p2b_error("bad_params", "verify.threshold 必须在 0.001-0.5 之间", 400, req_id)
        if vs.get("diff_region") is not None:
            try:
                vreg_px = _norm_rect_to_px(vs["diff_region"], sw, sh)
            except ValueError as e:
                return _p2b_error("bad_params", str(e), 400, req_id)
        else:
            pad = 60
            vreg_px = [
                max(0, min(sw - 1, min(sx, ex) - pad)),
                max(0, min(sh - 1, min(sy, ey) - pad)),
                max(1, min(sw, max(sx, ex) + pad)),
                max(1, min(sh, max(sy, ey) + pad)),
            ]
        verify_spec = {"region_px": vreg_px, "threshold": float(thr)}

    if not _user32.IsWindow(hwnd):
        return _p2b_error("window_not_found", f"目标窗口不存在: {hwnd}", 404, req_id)

    win_cls = _get_window_class(hwnd)
    restricted, r_reason = _is_restricted_drag_target(hwnd, win_cls)
    if restricted:
        _P2E_STATS["drag_restricted_blocked"] += 1
        log(f"drag restricted_target reason={r_reason} hwnd={hwnd}")
        return _p2b_error("restricted_target", f"拒绝在系统敏感目录或回收站执行拖拽（{r_reason}）", 403, req_id)

    if win_cls in DRAG_RESTRICTED_CLASSES:
        expected_params = {
            "target_hwnd": int(hwnd),
            "from_norm": [from_pair[0], from_pair[1]],
            "to_norm": [to_pair[0], to_pair[1]],
            "button": button,
        }
        ctok = d.get("confirm_token")
        if ctok is None:
            pend, perr = CONFIRM_STORE.create(
                action="drag",
                canonical_params=expected_params,
                target=f"hwnd:{hwnd}",
                summary=f"drag {button} in {win_cls} hwnd={hwnd}",
                executor=lambda _p: ({"ok": False, "error": "use_drag_endpoint"}, 400),
                payload_bytes=0,
            )
            if perr:
                return _p2b_error(perr[0], perr[1], perr[2], req_id)
            _P2E_STATS["drag_confirm_blocked"] += 1
            log(f"drag confirm_token_required cls={win_cls} hwnd={hwnd}")
            return _p2b_error(
                "confirm_token_required",
                "资源管理器/桌面拖拽必须携带绑定参数的单次 confirm_token",
                403,
                req_id,
                confirm_token=pend["confirm_id"],
                expires_at=pend["expires_at"],
            )
        if not isinstance(ctok, str) or not ctok.strip() or len(ctok) > 128:
            _P2E_STATS["drag_confirm_blocked"] += 1
            return _p2b_error("confirm_token_invalid", "confirm_token 非法", 403, req_id)
        ok_tok, terr = CONFIRM_STORE.verify_and_consume_token(
            ctok.strip(), "drag", expected_params, f"hwnd:{hwnd}"
        )
        if not ok_tok:
            _P2E_STATS["drag_confirm_blocked"] += 1
            log(f"drag confirm_token_invalid cls={win_cls} hwnd={hwnd}")
            return _p2b_error("confirm_token_invalid", terr[1], 403, req_id)

    if int(_user32.GetForegroundWindow() or 0) != hwnd:
        log(f"drag foreground_lost hwnd={hwnd}")
        return _p2b_error("foreground_lost", "目标窗口不在前台，拒绝拖拽", 409, req_id)

    _P2E_STATS["drag_count"] += 1
    down_flag = _MOUSEEVENTF_LEFTDOWN if button == "left" else _MOUSEEVENTF_RIGHTDOWN
    max_total_s = (steps * 50 + hold_ms + 2000) / 1000.0
    deadline = time.monotonic() + max_total_s
    held_buttons = set()
    held_vks = set()
    button_released = True
    before_img = None
    interrupted_err = None

    with action_slot() as got:
        if not got:
            return _p2b_error("foreground_lost", "上一个键鼠操作尚未完成", 409, req_id)
        try:
            if verify_spec is not None:
                before_img, _ = _grab_region_safe(verify_spec["region_px"])
            _user32.SetCursorPos(sx, sy)
            time.sleep(0.025)
            if int(_user32.GetForegroundWindow() or 0) != hwnd:
                interrupted_err = ("foreground_lost", "拖拽按下前窗口失焦", 409)
            elif time.monotonic() >= deadline:
                interrupted_err = ("timeout", "拖拽超过总耗时上限", 408)
            else:
                # 在发出按下事件前即登记，确保任意中断都必在 finally 发抬起并复核
                held_buttons.add(button)
                _send_mouse_button_event(down_flag)
                hold_end = time.monotonic() + (hold_ms / 1000.0)
                while time.monotonic() < hold_end:
                    if int(_user32.GetForegroundWindow() or 0) != hwnd:
                        interrupted_err = ("foreground_lost", "拖拽按住期间窗口失焦，已释放按键", 409)
                        break
                    if time.monotonic() >= deadline:
                        interrupted_err = ("timeout", "拖拽按住期间超时，已释放按键", 408)
                        break
                    time.sleep(min(0.03, max(0.005, hold_end - time.monotonic())))
                if interrupted_err is None:
                    for i in range(1, steps + 1):
                        if int(_user32.GetForegroundWindow() or 0) != hwnd:
                            interrupted_err = ("foreground_lost", "拖拽步进中窗口失焦，已释放按键", 409)
                            break
                        if time.monotonic() >= deadline:
                            interrupted_err = ("timeout", "拖拽步进超时，已强制松键", 408)
                            break
                        cx = round(sx + (ex - sx) * (i / float(steps)))
                        cy = round(sy + (ey - sy) * (i / float(steps)))
                        _user32.SetCursorPos(int(cx), int(cy))
                        time.sleep(0.025)
        except BaseException as e:
            _P2E_STATS["drag_interrupted_count"] += 1
            if isinstance(e, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            interrupted_err = ("input_failed", f"拖拽执行异常，已执行释放兜底: {e}", 500)
        finally:
            if held_buttons or held_vks:
                button_released = _release_held_inputs(extra_buttons=held_buttons, extra_vks=held_vks)
                if not button_released:
                    _P2E_STATS["drag_stuck_key_count"] += 1
                    log("drag CRITICAL button_release_verify_failed")

    if interrupted_err is not None:
        _P2E_STATS["drag_interrupted_count"] += 1
        if before_img is not None:
            del before_img
        log(f"drag aborted err={interrupted_err[0]} released={button_released} retries=0")
        return _p2b_error(interrupted_err[0], interrupted_err[1], interrupted_err[2], req_id, button_released=button_released)

    if verify_spec is not None and before_img is not None:
        time.sleep(0.12)
        after_img, gerr = _grab_region_safe(verify_spec["region_px"])
        if after_img is None:
            del before_img
            return _p2b_error("input_failed", f"拖拽后校验截屏失败: {gerr}", 500, req_id, button_released=button_released)
        dres = _compute_region_diff(before_img, after_img, verify_spec["region_px"], [], verify_spec["threshold"])
        del before_img
        del after_img
        ratio = round(float(dres.get("diff_ratio", 0.0)), 6)
        if not dres.get("ok"):
            log(f"drag verify_failed diff={ratio} released={button_released} retries=0")
            return _p2b_error(
                "verify_failed",
                f"拖拽完成但目标区域变化率 {ratio} 未达阈值 {verify_spec['threshold']}（0 次重试）",
                422,
                req_id,
                button_released=button_released,
                diff_ratio=ratio,
                verify_passed=False,
            )
        log(f"drag ok diff={ratio} released={button_released} retries=0")
        return jsonify(ok=True, button_released=button_released, diff_ratio=ratio, verify_passed=True), 200

    if before_img is not None:
        del before_img
    log(f"drag ok released={button_released} retries=0")
    return jsonify(ok=True, button_released=button_released), 200


@app.post("/context_menu")
def context_menu():
    """右键菜单双通道检测原语（P2e）：win32_menu + local_diff 兜底，严禁菜单偏移耦合，0 次重试。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    allowed = {"target_hwnd", "x_norm", "y_norm", "detect_timeout_ms", "request_id"}
    extra = set(d.keys()) - allowed
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)
    req_id, rerr = _parse_optional_req_id(d)
    if rerr:
        return _p2b_error("bad_params", rerr, 400)

    hwnd = d.get("target_hwnd")
    if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0:
        return _p2b_error("bad_params", "target_hwnd 必填且为正整数", 400, req_id)
    try:
        px, py = _norm_to_pixel_strict(d.get("x_norm"), d.get("y_norm"))
    except ValueError as e:
        return _p2b_error("bad_params", str(e), 400, req_id)

    detect_timeout_ms = d.get("detect_timeout_ms", CTX_DETECT_DEFAULT_MS)
    if not isinstance(detect_timeout_ms, int) or isinstance(detect_timeout_ms, bool) or not (CTX_DETECT_MIN_MS <= detect_timeout_ms <= CTX_DETECT_MAX_MS):
        return _p2b_error("bad_params", f"detect_timeout_ms 必须是 {CTX_DETECT_MIN_MS}-{CTX_DETECT_MAX_MS} 的整数", 400, req_id)

    if not _user32.IsWindow(hwnd):
        return _p2b_error("window_not_found", f"目标窗口不存在: {hwnd}", 404, req_id)
    if int(_user32.GetForegroundWindow() or 0) != hwnd:
        log(f"context_menu foreground_lost hwnd={hwnd}")
        return _p2b_error("foreground_lost", "目标窗口不在前台，拒绝发送右键", 409, req_id)

    _P2E_STATS["context_menu_count"] += 1
    sw, sh = _get_screen_size()
    menu_box = [
        max(0, min(sw - 1, px - 280)),
        max(0, min(sh - 1, py - 80)),
        max(1, min(sw, px + 340)),
        max(1, min(sh, py + 440)),
    ]
    target_pid = _get_window_pid(hwnd)
    before_popups = _snapshot_menu_popups(target_pid)
    before_img = None
    win32_hit = False
    diff_ratio = 0.0

    with action_slot() as got:
        if not got:
            return _p2b_error("foreground_lost", "上一个键鼠操作尚未完成", 409, req_id)
        before_img, _ = _grab_region_safe(menu_box)
        held = set()
        try:
            _user32.SetCursorPos(px, py)
            time.sleep(0.025)
            held.add("right")
            _send_mouse_button_event(_MOUSEEVENTF_RIGHTDOWN)
            time.sleep(0.03)
        finally:
            if held:
                _release_held_inputs(extra_buttons=held)

        deadline = time.monotonic() + (detect_timeout_ms / 1000.0)
        local_hit_at = None
        while time.monotonic() < deadline:
            if _check_win32_menu_signal(hwnd, target_pid, before_popups):
                win32_hit = True
                break
            if before_img is not None:
                after_img, _ = _grab_region_safe(menu_box)
                if after_img is not None:
                    dres = _compute_region_diff(before_img, after_img, menu_box, [], CTX_LOCAL_DIFF_THRESHOLD)
                    del after_img
                    cur_r = float(dres.get("diff_ratio", 0.0))
                    if cur_r > diff_ratio:
                        diff_ratio = cur_r
                    if cur_r >= CTX_LOCAL_DIFF_THRESHOLD and local_hit_at is None:
                        local_hit_at = time.monotonic()
            # 命中 local_diff 后留短暂窗口看是否补出 win32_menu，避免过度等待
            if local_hit_at is not None and (time.monotonic() - local_hit_at) >= 0.15:
                break
            time.sleep(0.05)

        if win32_hit and before_img is not None:
            after_img, _ = _grab_region_safe(menu_box)
            if after_img is not None:
                dres = _compute_region_diff(before_img, after_img, menu_box, [], CTX_LOCAL_DIFF_THRESHOLD)
                del after_img
                diff_ratio = max(diff_ratio, float(dres.get("diff_ratio", 0.0)))
        if before_img is not None:
            del before_img

    diff_ratio = round(diff_ratio, 6)
    if win32_hit:
        _P2E_STATS["context_menu_win32_count"] += 1
        log(f"context_menu ok method=win32_menu diff={diff_ratio} retries=0")
        return jsonify(ok=True, menu_detected=True, detect_method="win32_menu", diff_ratio=diff_ratio), 200
    if diff_ratio >= CTX_LOCAL_DIFF_THRESHOLD:
        _P2E_STATS["context_menu_diff_count"] += 1
        log(f"context_menu ok method=local_diff diff={diff_ratio} retries=0")
        return jsonify(ok=True, menu_detected=True, detect_method="local_diff", diff_ratio=diff_ratio), 200

    log(f"context_menu menu_not_detected diff={diff_ratio} retries=0")
    return _p2b_error(
        "menu_not_detected",
        "右键后未检测到菜单标志或局部像素变化（0 次重试）；请改用 Shift+F10 或 UIA 按钮",
        422,
        req_id,
        menu_detected=False,
        detect_method="none",
        diff_ratio=diff_ratio,
    )


@app.post("/hover")
def hover():
    """纯指针移动与驻留原语（P2e）：源码零按键/点击事件，可选 verify_region 校验悬停变化，0 次重试。"""
    if sys.platform != "win32":
        return _p2b_error("not_supported", "仅支持 Windows", 501)
    d = get_json_dict()
    if d is None:
        return _p2b_error("bad_params", "JSON 必须是对象", 400)
    allowed = {"target_hwnd", "x_norm", "y_norm", "hold_ms", "verify_region", "threshold", "request_id"}
    extra = set(d.keys()) - allowed
    if extra:
        return _p2b_error("bad_params", f"不支持的字段: {sorted(extra)}", 400)
    req_id, rerr = _parse_optional_req_id(d)
    if rerr:
        return _p2b_error("bad_params", rerr, 400)

    hwnd = d.get("target_hwnd")
    if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0:
        return _p2b_error("bad_params", "target_hwnd 必填且为正整数", 400, req_id)
    try:
        px, py = _norm_to_pixel_strict(d.get("x_norm"), d.get("y_norm"))
    except ValueError as e:
        return _p2b_error("bad_params", str(e), 400, req_id)

    hold_ms = d.get("hold_ms", HOVER_HOLD_DEFAULT_MS)
    if not isinstance(hold_ms, int) or isinstance(hold_ms, bool) or not (HOVER_HOLD_MIN_MS <= hold_ms <= HOVER_HOLD_MAX_MS):
        return _p2b_error("bad_params", f"hold_ms 必须是 {HOVER_HOLD_MIN_MS}-{HOVER_HOLD_MAX_MS} 的整数", 400, req_id)

    threshold = d.get("threshold", DIFF_DEFAULT_THRESHOLD)
    if not is_number(threshold) or not (0.001 <= float(threshold) <= 0.5):
        return _p2b_error("bad_params", "threshold 必须在 0.001-0.5 之间", 400, req_id)
    threshold = float(threshold)

    sw, sh = _get_screen_size()
    vreg_px = None
    if d.get("verify_region") is not None:
        try:
            vreg_px = _norm_rect_to_px(d["verify_region"], sw, sh)
        except ValueError as e:
            return _p2b_error("bad_params", str(e), 400, req_id)

    if not _user32.IsWindow(hwnd):
        return _p2b_error("window_not_found", f"目标窗口不存在: {hwnd}", 404, req_id)
    if int(_user32.GetForegroundWindow() or 0) != hwnd:
        log(f"hover foreground_lost hwnd={hwnd}")
        return _p2b_error("foreground_lost", "目标窗口不在前台，拒绝悬停", 409, req_id)

    _P2E_STATS["hover_count"] += 1
    before_img = None
    t0 = time.monotonic()
    with action_slot() as got:
        if not got:
            return _p2b_error("foreground_lost", "上一个操作尚未完成", 409, req_id)
        if vreg_px is not None:
            before_img, _ = _grab_region_safe(vreg_px)
        _user32.SetCursorPos(px, py)
        hold_end = time.monotonic() + (hold_ms / 1000.0)
        while time.monotonic() < hold_end:
            if int(_user32.GetForegroundWindow() or 0) != hwnd:
                if before_img is not None:
                    del before_img
                log(f"hover foreground_lost_during_hold hwnd={hwnd}")
                return _p2b_error("foreground_lost", "悬停驻留期间窗口失焦", 409, req_id)
            time.sleep(min(0.05, max(0.005, hold_end - time.monotonic())))
        hovered_ms = int(round((time.monotonic() - t0) * 1000.0))

        if vreg_px is not None and before_img is not None:
            after_img, _ = _grab_region_safe(vreg_px)
            if after_img is not None:
                dres = _compute_region_diff(before_img, after_img, vreg_px, [], threshold)
                del before_img
                del after_img
                ratio = round(float(dres.get("diff_ratio", 0.0)), 6)
                if ratio < threshold:
                    log(f"hover verify_failed diff={ratio} ms={hovered_ms} retries=0")
                    return _p2b_error(
                        "verify_failed",
                        f"悬停后指定区域变化率 {ratio} 未达阈值 {threshold}（0 次重试）",
                        422,
                        req_id,
                        hovered_ms=hovered_ms,
                        diff_ratio=ratio,
                        verify_passed=False,
                    )
                log(f"hover ok diff={ratio} ms={hovered_ms} retries=0")
                return jsonify(ok=True, hovered_ms=hovered_ms, diff_ratio=ratio, verify_passed=True), 200
            del before_img

    log(f"hover ok ms={hovered_ms} retries=0")
    return jsonify(ok=True, hovered_ms=hovered_ms), 200


# ---------------------------------------------------------------------------
# P2f: 纯只读链路诊断 GET /diag/route + 只读静态配置 config/app_profiles.json
# ---------------------------------------------------------------------------

_TUN_IFACE_RE = re.compile(r"(tun|wintun|tap|ikuuu|clash|mihomo|sing-?box)", re.IGNORECASE)


def _run_readonly_cmd(argv: list, timeout_s: float = DIAG_SUBPROCESS_TIMEOUT_S) -> tuple:
    """只读外部命令执行：强制参数数组 + shell=False + 硬超时强杀，0 次重试。"""
    flags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = None
    try:
        proc = subprocess.Popen(
            list(argv),
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
        out, _ = proc.communicate(timeout=float(timeout_s))
        return proc.returncode == 0, out or "", False
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        shell=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=1.0,
                        creationflags=flags,
                    )
                else:
                    proc.kill()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return False, "", True
    except Exception:
        return False, "", False


def _probe_tailscale_serve_status() -> str:
    """只读检查 tailscale serve status（不泄露域名、公网 IP 或原始 stdout）。"""
    ok, out, timed_out = _run_readonly_cmd(["tailscale", "serve", "status"], DIAG_SUBPROCESS_TIMEOUT_S)
    if timed_out or not ok:
        return "unknown"
    text = (out or "").lower()
    if "no serve config" in text:
        return "inactive"
    if "127.0.0.1:8765" in text or "localhost:8765" in text:
        return "active"
    return "inactive"


def _probe_tun_adapter_detected() -> bool:
    """只读检查 netsh interface show interface 是否存在已连接的 TUN/代理适配器。"""
    ok, out, timed_out = _run_readonly_cmd(["netsh", "interface", "show", "interface"], DIAG_SUBPROCESS_TIMEOUT_S)
    if timed_out or not ok:
        return False
    for line in (out or "").splitlines():
        ll = line.lower()
        if ("connected" in ll or "已连接" in line) and ("disconnected" not in ll and "已断开" not in line):
            if _TUN_IFACE_RE.search(line):
                return True
    return False


def _load_app_profiles_meta() -> tuple:
    """只读加载 config/app_profiles.json，校验 8 类应用与安全红线；缺失或损坏返 ('invalid', [], err)。"""
    try:
        with open(APP_PROFILES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return "invalid", [], "app_profiles_missing_or_corrupt"
    if not isinstance(data, dict):
        return "invalid", [], "app_profiles_not_object"
    ver = data.get("version")
    profiles = data.get("profiles")
    if not isinstance(ver, str) or not ver.strip() or not isinstance(profiles, dict):
        return "invalid", [], "app_profiles_schema_invalid"
    missing = [k for k in REQUIRED_APP_PROFILES if k not in profiles]
    if missing:
        return "invalid", [], "app_profiles_incomplete"
    for k in REQUIRED_APP_PROFILES:
        ent = profiles.get(k)
        if not isinstance(ent, dict):
            return "invalid", [], "app_profiles_entry_invalid"
        forb = ent.get("forbidden") or []
        if not isinstance(forb, list) or not all(r in forb for r in REQUIRED_PROFILE_REDLINES):
            return "invalid", [], "app_profiles_redline_missing"
    return ver.strip(), list(REQUIRED_APP_PROFILES), None


def _build_diag_route_payload(
    loopback_only_ok: bool,
    bind_addr: str,
    transfer_dir_ok: bool,
    transfer_dir_realpath: str,
    exec_ext_guard_ok: bool,
    todesk_service_running: bool,
    tailscale_serve_status: str,
    tun_adapter_detected: bool,
    app_profiles_version: str,
    profiles_err=None,
) -> dict:
    """纯函数构建 /diag/route 响应与脱敏 hints（不含公网 IP/私钥/TOKEN/隐私目录）。"""
    hints = []
    if loopback_only_ok:
        hints.append("本地回环正常：服务仅绑定 127.0.0.1:8765。")
    else:
        hints.append("告警：绑定地址不是纯本地回环 127.0.0.1:8765。")

    if tailscale_serve_status == "active":
        hints.append("Tailscale Serve 转发映射处于激活状态（本诊断不修改任何路由）。")
    elif tailscale_serve_status == "inactive" and tun_adapter_detected:
        hints.append("对外链路可能受阻：Tailscale Serve 未激活且检测到 TUN 适配器；本地回环 127.0.0.1:8765 仍可用。")
    elif tailscale_serve_status == "inactive":
        hints.append("对外链路提示：Tailscale Serve 未激活；仅本机回环 127.0.0.1:8765 可用。")
    else:
        hints.append("外部 CLI 状态未知：tailscale serve status 查询失败或超时，不影响本地回环诊断。")

    if tun_adapter_detected and tailscale_serve_status == "active":
        hints.append("检测到已连接 TUN 适配器；若远端访问抖动，请人工检查分流规则（服务禁止自动改路由）。")

    if not transfer_dir_ok:
        hints.append("告警：transfer 隔离目录异常或为重解析点。")
    if not exec_ext_guard_ok:
        hints.append("告警：可执行后缀黑名单校验不完整。")
    if todesk_service_running:
        hints.append("提示：ToDesk_Service 运行中可能拦截模拟键鼠注入（服务不自动启停用户服务）。")
    if app_profiles_version == "invalid":
        hints.append(f"告警：config/app_profiles.json 缺失或损坏（{profiles_err or 'invalid'}）。")

    return {
        "ok": True,
        "loopback_only_ok": bool(loopback_only_ok),
        "bind_addr": bind_addr,
        "transfer_dir_ok": bool(transfer_dir_ok),
        "transfer_dir_realpath": transfer_dir_realpath,
        "exec_ext_guard_ok": bool(exec_ext_guard_ok),
        "todesk_service_running": bool(todesk_service_running),
        "tailscale_serve_status": tailscale_serve_status,
        "tun_adapter_detected": bool(tun_adapter_detected),
        "app_profiles_version": app_profiles_version,
        "hints": hints,
    }


@app.get("/diag/route")
def diag_route():
    """纯只读链路与安全基线诊断（P2f）：无参数，shell=False，<=1500ms 超时，0 次重试，严禁写系统配置。"""
    try:
        bind_addr = f"{BOUND_HOST}:{BOUND_PORT}"
        loopback_only_ok = (BOUND_HOST == "127.0.0.1" and BOUND_PORT == 8765)
        transfer_realpath = os.path.realpath(TRANSFER_DIR)
        transfer_dir_ok = bool(TRANSFER_MGR.is_ready())
        exec_ext_guard_ok = REQUIRED_FORBIDDEN_EXTS.issubset(FORBIDDEN_EXTENSIONS)
        todesk = _query_todesk_status()
        todesk_svc_running = (todesk.get("service_status") == "running")
        ts_status = _probe_tailscale_serve_status()
        tun_detected = _probe_tun_adapter_detected()
        prof_ver, _, prof_err = _load_app_profiles_meta()

        payload = _build_diag_route_payload(
            loopback_only_ok=loopback_only_ok,
            bind_addr=bind_addr,
            transfer_dir_ok=transfer_dir_ok,
            transfer_dir_realpath=transfer_realpath,
            exec_ext_guard_ok=exec_ext_guard_ok,
            todesk_service_running=todesk_svc_running,
            tailscale_serve_status=ts_status,
            tun_adapter_detected=tun_detected,
            app_profiles_version=prof_ver,
            profiles_err=prof_err,
        )
        log(f"diag_route ok ts={ts_status} tun={tun_detected} prof={prof_ver}")
        return jsonify(payload), 200
    except Exception as e:
        log("diag_route diag_failed")
        return _p2b_error("diag_failed", f"只读链路诊断失败: {type(e).__name__}", 500)


if __name__ == "__main__":
    host, port = validate_startup_config()
    print(f"windows-for-muse v{VERSION} ({PHASE}) 监听 {host}:{port}（仅本机）", flush=True)
    app.run(host=host, port=port, threaded=True, use_reloader=False)
