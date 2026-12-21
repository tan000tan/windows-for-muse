"""本地截屏点击服务 v2.2。默认只绑 127.0.0.1，不对公网开放。

v2.2 变更：/type 在 Windows 下改用 SendInput + KEYEVENTF_UNICODE 逐字注入，
绕过中文输入法候选框截胡，并支持直接输入中文（不碰剪贴板）。

坐标约定：所有点击坐标用 0-1000 归一化坐标（左上 0,0，右下 1000,1000），
与截图缩放、Windows 显示缩放比例无关，服务端自行换算到真实像素。

权限认知：看图 + 任意点击 + 键盘输入 = 完整桌面控制权。按键白名单和危险
组合黑名单只是防误操作护栏，不是安全隔离边界。真正的边界是：只绑本机
（或 Tailscale 私有 IP）+ TOKEN + 手动启停。UAC 关闭时尤其如此。
"""
import hmac
import io
import math
import os
import secrets
import sys
import threading
import time
import unicodedata
from collections import defaultdict, deque
from contextlib import contextmanager

import pyautogui
from flask import Flask, jsonify, request, send_file
from PIL import Image, ImageGrab

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004
    _INPUT_KEYBOARD = 1

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),  # ULONG_PTR
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),  # ULONG_PTR
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT(ctypes.Structure):
        # union 必须包含最大的 MOUSEINPUT，确保 64 位下 sizeof(INPUT) == 40
        class _U(ctypes.Union):
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int)
    _user32.SendInput.restype = wintypes.UINT

pyautogui.FAILSAFE = True  # 鼠标甩到屏幕左上角可紧急中止下一次操作
pyautogui.PAUSE = 0.05

TOKEN = (os.environ.get("PC_AGENT_TOKEN") or "").strip() or secrets.token_hex(24)
if len(TOKEN) < 32:
    raise SystemExit("PC_AGENT_TOKEN 太短（至少 32 字符），拒绝启动")
HOST = os.environ.get("PC_AGENT_HOST", "127.0.0.1")
PORT = int(os.environ.get("PC_AGENT_PORT", "8765"))
MAX_SHOT_WIDTH = 1280
MAX_TYPE_LEN = 500
RATE_LIMIT_PER_MIN = 120  # 单个来源 IP 每分钟请求上限

ALLOWED_KEYS = {
    "enter", "esc", "tab", "space", "backspace", "delete",
    "up", "down", "left", "right", "home", "end",
    "pageup", "pagedown", "ctrl", "alt", "shift",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
}
# 防误操作黑名单（不是安全边界：点击开始菜单同样能开终端）
BLOCKED_COMBOS = {
    frozenset(("alt", "f4")),
    frozenset(("ctrl", "esc")),
    frozenset(("ctrl", "shift", "esc")),
    frozenset(("ctrl", "alt", "delete")),
}

app = Flask(__name__)
ACTION_LOCK = threading.Lock()
_rate_hits = defaultdict(deque)
_rate_lock = threading.Lock()


def log(action: str) -> None:
    # 只记动作类型和来源，不记输入内容
    print(f"[{time.strftime('%H:%M:%S')}] {request.remote_addr} {action}", flush=True)


@app.before_request
def guard():
    """统一鉴权 + 限流，避免以后加路由漏检。"""
    if not hmac.compare_digest(request.headers.get("X-Token", ""), TOKEN):
        time.sleep(0.3)  # 鉴权失败退避，拖慢爆破
        return "no", 403
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits[request.remote_addr]
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= RATE_LIMIT_PER_MIN:
            return jsonify(ok=False, error="请求太频繁"), 429
        hits.append(now)
    return None


@contextmanager
def action_slot():
    """键鼠操作互斥：并发请求直接 409，不排队串台。"""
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


def to_pixel(nx, ny):
    if not (is_number(nx) and is_number(ny)):
        raise ValueError("坐标必须是数字")
    if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
        raise ValueError("坐标必须在 0-1000 之间")
    w, h = pyautogui.size()
    # 夹紧到 [1, w-2]x[1, h-2]，避免角点触发 FAILSAFE
    x = min(max(round(nx / 1000 * (w - 1)), 1), w - 2)
    y = min(max(round(ny / 1000 * (h - 1)), 1), h - 2)
    return x, y


@app.errorhandler(pyautogui.FailSafeException)
def failsafe(_e):
    return jsonify(ok=False, error="紧急中止已触发（鼠标在屏幕角落）"), 409


@app.get("/health")
def health():
    w, h = pyautogui.size()
    return jsonify(ok=True, screen=[w, h])


@app.get("/shot")
def shot():
    try:
        img = ImageGrab.grab().convert("RGB")  # 只截主屏
    except OSError as e:
        return jsonify(ok=False, error=f"截屏失败（可能处于锁屏状态）: {e}"), 503
    if img.width > MAX_SHOT_WIDTH:
        img = img.resize(
            (MAX_SHOT_WIDTH, round(img.height * MAX_SHOT_WIDTH / img.width)),
            Image.Resampling.LANCZOS,
        )
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    buf.seek(0)
    log("shot")
    return send_file(buf, mimetype="image/jpeg")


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
    with action_slot() as got:
        if not got:
            return jsonify(ok=False, error="上一个操作还没完成"), 409
        pyautogui.click(x, y, clicks=clicks, button=button)
    log(f"click {button} x{clicks} at ({d.get('x')},{d.get('y')})")
    return jsonify(ok=True)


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
    # Windows 一个滚轮刻度 WHEEL_DELTA=120，amount 按格数换算
    delta = amount * 120 if sys.platform == "win32" else amount
    with action_slot() as got:
        if not got:
            return jsonify(ok=False, error="上一个操作还没完成"), 409
        if pos:
            pyautogui.moveTo(*pos)
        pyautogui.scroll(delta)
    log(f"scroll {amount}")
    return jsonify(ok=True)


def send_unicode_text(text: str) -> None:
    """Windows: SendInput + KEYEVENTF_UNICODE 逐字符注入。

    不走虚拟键码，中文输入法的拼音候选框截胡不了；中文和 emoji
    （代理对）也能直接输入，全程不碰剪贴板。

    注意：Windows 11 TSF（如新版记事本）在一次 SendInput 批量塞入多个
    非 ASCII KEYEVENTF_UNICODE 事件时会出现“重复批次最后一个字”的已知问题，
    因此必须按单字符（BMP=2事件，非BMP代理对=4事件）逐个发送并留短间隔。
    """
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
            raise OSError(f"SendInput 只送出 {sent}/{len(events)} 个事件，"
                          f"Win32 错误码 {ctypes.get_last_error()}"
                          "（87=参数错误；0 且无错误码时查 ToDesk 等远控拦截）")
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
        # 禁止控制字符（含换行/制表/C1控制符）与非法孤立代理字符：
        # 回车、Tab 请用 /key 单独发，避免在终端里直接执行命令
        return jsonify(ok=False, error="不支持换行/制表等控制字符或非法字符"), 400
    with action_slot() as got:
        if not got:
            return jsonify(ok=False, error="上一个操作还没完成"), 409
        try:
            if sys.platform == "win32":
                send_unicode_text(text)
            elif all(32 <= ord(c) <= 126 for c in text):
                pyautogui.write(text, interval=0.01)
            else:
                return jsonify(ok=False,
                               error="非 Windows 只支持可打印 ASCII"), 400
        except OSError as e:
            return jsonify(ok=False, error=str(e)), 500
    log(f"type {len(text)} chars")
    return jsonify(ok=True)


@app.post("/key")
def key():
    d = get_json_dict()
    if d is None:
        return jsonify(ok=False, error="JSON 必须是对象"), 400
    if "keys" in d:
        keys = d["keys"]
    elif d.get("key"):
        keys = [d["key"]]
    else:
        keys = []
    if not isinstance(keys, list) or not (1 <= len(keys) <= 4) \
            or not all(isinstance(k, str) for k in keys):
        return jsonify(ok=False, error="keys 必须是 1-4 个字符串的列表"), 400
    keys = [k.lower() if len(k) > 1 else k for k in keys]
    if any(k not in ALLOWED_KEYS and not (len(k) == 1 and 32 <= ord(k) <= 126)
           for k in keys):
        return jsonify(ok=False, error="按键不在允许列表"), 400
    key_set = frozenset(keys)
    if any(combo <= key_set for combo in BLOCKED_COMBOS):
        return jsonify(ok=False, error="该组合键已被拦截（防误操作）"), 400
    with action_slot() as got:
        if not got:
            return jsonify(ok=False, error="上一个操作还没完成"), 409
        if len(keys) == 1:
            pyautogui.press(keys[0])
        else:
            pyautogui.hotkey(*keys)
    shown = "+".join(k if len(k) > 1 else "*" for k in keys)  # 单字符脱敏
    log(f"key {shown}")
    return jsonify(ok=True)


if __name__ == "__main__":
    print("TOKEN:", TOKEN)
    print("注意：启动后请最小化这个窗口，避免截图把 TOKEN 截进去")
    print(f"监听 {HOST}:{PORT}（默认仅本机，公网访问不到）")
    if HOST == "0.0.0.0":
        print("警告：绑 0.0.0.0 会同时暴露在局域网明文 HTTP 下，不要这样用；"
              "远程请只绑 Tailscale 的 100.x 地址并配 ACL")
    elif HOST not in ("127.0.0.1", "localhost", "::1"):
        print("警告：已绑非本机地址，请确认只在私有网络内使用，不要映射到公网")
    app.run(host=HOST, port=PORT)
