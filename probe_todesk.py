"""ToDesk 三通道（invoke / click / type）受控实测脚本（P2a）。

设计约束：
- 仅记录通道状态（ok/error/elapsed_ms/len_match），绝不记录或输出任何输入文本内容或 TOKEN。
- --mode baseline：不启停 ToDesk_Service，仅测当前（Stopped）基线三通道。
- --mode todesk-cycle：需管理员权限短开短关 ToDesk_Service；若当前非管理员，直接报 blocked_requires_admin
  且绝不弹 UAC / 绝不提权。管理员运行期间用 try/finally 确保测完必恢复 Stopped。
"""
import argparse
import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8765"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_PATH = os.path.join(BASE_DIR, "token.txt")
OUT_JSON = os.path.join(BASE_DIR, "todesk_probe.json")

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass
user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
)
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = (wintypes.HWND,)
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
user32.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p)
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.PeekMessageW.argtypes = (ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
user32.TranslateMessage.argtypes = (ctypes.c_void_p,)
user32.DispatchMessageW.argtypes = (ctypes.c_void_p,)
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetSystemMetrics.restype = ctypes.c_int


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _load_token() -> str:
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        return f.read().strip()


def _http(token: str, method: str, path: str, body=None, timeout=10):
    headers = {"X-Token": token}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), round((time.perf_counter() - t0) * 1000, 1)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"error": f"http_{e.code}"}
        return e.code, parsed, round((time.perf_counter() - t0) * 1000, 1)


def _service_status() -> str:
    p = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", "(Get-Service -Name ToDesk_Service -ErrorAction SilentlyContinue).Status"],
        capture_output=True, text=True, timeout=5,
    )
    return (p.stdout or "").strip().lower() or "not_installed"


def _probe_three_channels(token: str) -> dict:
    """对本地原生 Win32 夹具窗口实测 invoke / click / type 三通道（仅记通道状态，不记输入内容）。"""
    orig_fg = int(user32.GetForegroundWindow() or 0)
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)

    WS_OVERLAPPEDWINDOW = 0x00CF0000
    WS_VISIBLE = 0x10000000
    WS_CHILD = 0x40000000
    WS_BORDER = 0x00800000
    BS_PUSHBUTTON = 0x00000000
    ES_AUTOHSCROLL = 0x0080

    # 用独立窗口承载：1 个原生 Button（测 invoke + click）和 1 个原生 EDIT（测 type）
    clicked_btn = [False]
    # WNDPROC for intercepting WM_COMMAND (BN_CLICKED)
    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_void_p)
    user32.SetWindowLongPtrW.restype = ctypes.c_void_p

    hwnd_host = user32.CreateWindowExW(
        0, "STATIC", "WFM-ToDesk-Probe-Fixture", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        320, 260, 620, 240, None, None, None, None,
    )
    hwnd_btn = user32.CreateWindowExW(
        0, "BUTTON", "ProbeBtn", WS_CHILD | WS_VISIBLE | BS_PUSHBUTTON,
        30, 30, 180, 48, hwnd_host, 1001, None, None,
    )
    hwnd_edit = user32.CreateWindowExW(
        0, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_BORDER | ES_AUTOHSCROLL,
        30, 100, 520, 40, hwnd_host, 1002, None, None,
    )

    def _wndproc(hwnd, msg, wp, lp):
        if msg == 0x0111 and (wp & 0xFFFF) == 1001 and ((wp >> 16) & 0xFFFF) == 0:
            clicked_btn[0] = True
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    cb_proc = WNDPROC(_wndproc)
    orig_proc = user32.SetWindowLongPtrW(hwnd_host, -4, ctypes.cast(cb_proc, ctypes.c_void_p))
    user32.ShowWindow(hwnd_host, 5)
    msg = wintypes.MSG()

    def pump(sec: float):
        end = time.monotonic() + sec
        while time.monotonic() < end:
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.01)

    def http_pumped(method, path, body=None):
        box = {}
        def _run():
            box["r"] = _http(token, method, path, body)
        t = threading.Thread(target=_run)
        t.start()
        while t.is_alive():
            pump(0.01)
        return box["r"]

    # 注意：绝不把此探针文本写进报告或日志
    probe_text = "probe-ok-123"
    out = {}
    try:
        http_pumped("POST", "/activate_window", {"handle": int(hwnd_host)})
        pump(0.15)

        # 1. invoke 通道（隔离线程调 UIA InvokePattern，不阻塞主窗口消息泵）
        inv_box = {}
        def _do_invoke():
            t0 = time.perf_counter()
            try:
                sys.coinit_flags = 0
                import comtypes.client
                from comtypes.gen import UIAutomationClient as uia
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
                auto = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
                el = auto.ElementFromHandle(int(hwnd_btn))
                pat = el.GetCurrentPattern(uia.UIA_InvokePatternId)
                inv = pat.QueryInterface(uia.IUIAutomationInvokePattern)
                inv.Invoke()
                inv_box["res"] = {"ok": True, "error": None, "ms": round((time.perf_counter() - t0) * 1000, 1)}
            except Exception as e:
                inv_box["res"] = {"ok": False, "error": type(e).__name__, "ms": round((time.perf_counter() - t0) * 1000, 1)}
            finally:
                try:
                    import comtypes
                    comtypes.CoUninitialize()
                except Exception:
                    pass

        clicked_btn[0] = False
        it = threading.Thread(target=_do_invoke)
        it.start()
        while it.is_alive():
            pump(0.01)
        pump(0.1)
        inv_res = inv_box.get("res", {"ok": False, "error": "no_result", "ms": 0})
        inv_res["effect_received"] = bool(clicked_btn[0])
        out["invoke"] = inv_res

        # 2. click 通道
        clicked_btn[0] = False
        pt_b = wintypes.POINT(90, 24)
        user32.ClientToScreen(hwnd_btn, ctypes.byref(pt_b))
        st_c, d_c, dt_c = http_pumped("POST", "/click", {
            "x": round(pt_b.x / max(1, sw - 1) * 1000, 2),
            "y": round(pt_b.y / max(1, sh - 1) * 1000, 2),
        })
        pump(0.15)
        out["click"] = {
            "http_status": st_c,
            "api_ok": bool(d_c.get("ok")),
            "error": d_c.get("error"),
            "effect_received": bool(clicked_btn[0]),
            "ms": dt_c,
        }

        # 3. type 通道（先点击编辑框聚焦，只记长度与匹配布尔，绝不记录文本内容）
        pt_e = wintypes.POINT(40, 20)
        user32.ClientToScreen(hwnd_edit, ctypes.byref(pt_e))
        http_pumped("POST", "/click", {
            "x": round(pt_e.x / max(1, sw - 1) * 1000, 2),
            "y": round(pt_e.y / max(1, sh - 1) * 1000, 2),
        })
        user32.SendMessageW(hwnd_edit, 0x000C, 0, ctypes.create_unicode_buffer(""))
        pump(0.1)
        st_t, d_t, dt_t = http_pumped("POST", "/type", {"text": probe_text})
        pump(0.25)
        ln = user32.GetWindowTextLengthW(hwnd_edit)
        buf = ctypes.create_unicode_buffer(ln + 1)
        user32.GetWindowTextW(hwnd_edit, buf, ln + 1)
        got = buf.value
        out["type"] = {
            "http_status": st_t,
            "api_ok": bool(d_t.get("ok")),
            "error": d_t.get("error"),
            "expected_len": len(probe_text),
            "received_len": len(got),
            "exact_match": (got == probe_text),
            "ms": dt_t,
        }
    finally:
        user32.SetWindowLongPtrW(hwnd_host, -4, orig_proc)
        user32.DestroyWindow(hwnd_host)
        if orig_fg:
            user32.SetForegroundWindow(orig_fg)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("baseline", "todesk-cycle"), default="baseline")
    args = ap.parse_args()

    token = _load_token()
    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    report = {
        "timestamp": ts,
        "mode": args.mode,
        "is_admin": _is_admin(),
        "baseline_stopped": None,
        "todesk_running": None,
        "final_service_status": None,
    }

    if args.mode == "baseline":
        st_before = _service_status()
        report["baseline_stopped"] = {
            "service_status": st_before,
            "channels": _probe_three_channels(token),
        }
        report["todesk_running"] = {
            "status": "blocked_requires_admin" if not _is_admin() else "not_run_in_baseline_mode",
            "reason": "current_shell_is_admin=False; ToDesk_Service DACL grants START/STOP only to SYSTEM and Administrators" if not _is_admin() else "use --mode todesk-cycle",
            "channels": None,
        }
        report["final_service_status"] = _service_status()
    else:
        if not _is_admin():
            report["todesk_running"] = {
                "status": "blocked_requires_admin",
                "reason": "ToDesk_Service start/stop requires Administrator rights; refusing to trigger UAC",
                "channels": None,
            }
            report["final_service_status"] = _service_status()
            with open(OUT_JSON, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 2
        try:
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", "Start-Service -Name ToDesk_Service"], check=True, timeout=15)
            time.sleep(2.0)
            report["todesk_running"] = {
                "status": "probed",
                "service_status": _service_status(),
                "channels": _probe_three_channels(token),
            }
        finally:
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", "Stop-Service -Name ToDesk_Service -Force -ErrorAction SilentlyContinue"], timeout=15)
            time.sleep(1.0)
            report["final_service_status"] = _service_status()

    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
