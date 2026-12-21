"""windows-for-muse 独立 UIA 子进程 worker (P0b + P2c)。

设计约束：
- comtypes 直调 IUIAutomation，不使用 pywinauto 封装层。
- 仅在显式调用 cmd="probe" 时使用 SendMessageTimeoutW(WM_GETOBJECT, ..., SMTO_ABORTIFHUNG|SMTO_BLOCK, timeout_ms)，
  绝不在 HTTP 主线程发 WM_GETOBJECT，也绝不注入启动参数或读写目标内存。
- 启动前设置 Per-Monitor V2 DPI 感知与 COM MTA（sys.coinit_flags = 0）。
- 通过 stdin/stdout 行分隔 JSON（ensure_ascii=True）与主服务通信。
- 边遍历边流式输出元素，便于父进程在 timeout 硬杀隔离时保留已收集部分结果。
- set_value 强制先查 CurrentIsPassword，为 True 硬拒 password_field_blocked 且绝不读取/记录 value 明文。
"""
import collections
import ctypes
from ctypes import wintypes
import hashlib
import json
import sys
import time

# 必须在导入 comtypes 前设置为 MTA（COINIT_MULTITHREADED = 0）
sys.coinit_flags = 0

if sys.platform == "win32":
    try:
        _u32_dpi = ctypes.WinDLL("user32", use_last_error=True)
        _u32_dpi.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        _u32_dpi.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if not _u32_dpi.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            raise OSError("SetProcessDpiAwarenessContext failed")
    except Exception:
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.WinDLL("user32").SetProcessDPIAware()
            except Exception:
                pass

import comtypes
import comtypes.client
from comtypes import COMError
from comtypes.gen import UIAutomationClient as uia

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.IsWindow.argtypes = (wintypes.HWND,)
_user32.IsWindow.restype = wintypes.BOOL
_user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
_user32.GetAncestor.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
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
_GA_ROOT = 2
_WM_GETOBJECT = 0x003D
_OBJID_CLIENT = -4
_SMTO_BLOCK = 0x0001
_SMTO_ABORTIFHUNG = 0x0002
_ERROR_TIMEOUT = 1460

INTERACTIVE_ROLE_MAP = {
    uia.UIA_ButtonControlTypeId: "button",
    uia.UIA_CheckBoxControlTypeId: "checkbox",
    uia.UIA_ComboBoxControlTypeId: "combobox",
    uia.UIA_EditControlTypeId: "edit",
    uia.UIA_HyperlinkControlTypeId: "hyperlink",
    uia.UIA_ListItemControlTypeId: "listitem",
    uia.UIA_MenuItemControlTypeId: "menuitem",
    uia.UIA_RadioButtonControlTypeId: "radiobutton",
    uia.UIA_SliderControlTypeId: "slider",
    uia.UIA_SpinnerControlTypeId: "spinner",
    uia.UIA_TabItemControlTypeId: "tabitem",
    uia.UIA_TreeItemControlTypeId: "treeitem",
    uia.UIA_SplitButtonControlTypeId: "splitbutton",
    uia.UIA_DataItemControlTypeId: "dataitem",
}

MAX_VISITED = 2000


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def _rect_px_to_norm(rect_px, sw: int, sh: int):
    left, top, right, bottom = rect_px
    return [
        min(max(round(left / sw * 1000), 0), 1000),
        min(max(round(top / sh * 1000), 0), 1000),
        min(max(round(right / sw * 1000), 0), 1000),
        min(max(round(bottom / sh * 1000), 0), 1000),
    ]


def _get_runtime_key(el):
    try:
        rid = el.GetRuntimeId()
        if rid:
            return tuple(int(v) for v in rid)
    except Exception:
        pass
    return None


def _runtime_id_hash(rkey) -> str:
    """将 UIA RuntimeId 元组转为稳定 SHA-256 截断哈希（32 hex = 128 bit）。"""
    if not rkey:
        return ""
    raw = ",".join(str(v) for v in rkey).encode("ascii")
    return hashlib.sha256(raw).hexdigest()[:32]


def _safe_is_password(el) -> bool:
    """检查 UIA IsPassword 属性；读失败时保守返回 False 由上层只读/Pattern 校验兜底。"""
    try:
        return bool(el.CurrentIsPassword)
    except Exception:
        return False


def _read_element_rect_px(el):
    try:
        br = el.CurrentBoundingRectangle
        return [int(br.left), int(br.top), int(br.right), int(br.bottom)]
    except Exception:
        return [0, 0, 0, 0]


def _read_element_state(el) -> dict:
    """读取元素可比对业务状态快照（密码框严格跳过 Value 读取，不含敏感正文）。"""
    state = {}
    is_pwd = _safe_is_password(el)
    try:
        state["name"] = el.CurrentName or ""
    except Exception:
        pass
    try:
        state["enabled"] = bool(el.CurrentIsEnabled)
    except Exception:
        pass
    try:
        ct = int(el.CurrentControlType)
        role = INTERACTIVE_ROLE_MAP.get(ct)
    except Exception:
        role = None
    try:
        pat = el.GetCurrentPattern(uia.UIA_TogglePatternId)
        if pat:
            tog = pat.QueryInterface(uia.IUIAutomationTogglePattern)
            st = int(tog.CurrentToggleState)
            state["toggle_state"] = st
            if st == uia.ToggleState_On:
                state["checked"] = True
            elif st == uia.ToggleState_Off:
                state["checked"] = False
            else:
                state["checked"] = None
    except Exception:
        pass
    try:
        pat = el.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
        if pat:
            sel = pat.QueryInterface(uia.IUIAutomationSelectionItemPattern)
            sel_val = bool(sel.CurrentIsSelected)
            state["selected"] = sel_val
            if "checked" not in state and role in ("radiobutton", "listitem", "tabitem", "treeitem"):
                state["checked"] = sel_val
    except Exception:
        pass
    try:
        pat = el.GetCurrentPattern(uia.UIA_ExpandCollapsePatternId)
        if pat:
            ec = pat.QueryInterface(uia.IUIAutomationExpandCollapsePattern)
            state["is_expanded"] = int(ec.CurrentExpandCollapseState)
    except Exception:
        pass
    if not is_pwd:
        try:
            pat = el.GetCurrentPattern(uia.UIA_ValuePatternId)
            if pat:
                vp = pat.QueryInterface(uia.IUIAutomationValuePattern)
                val = vp.CurrentValue
                state["value"] = "" if val is None else str(val)
        except Exception:
            pass
    return state


def _read_checked_state(el, role: str):
    """仅对可切换/可选中控件读取状态，返回 True/False 或 None（不可读取时）。"""
    if role in ("checkbox", "button", "menuitem", "splitbutton"):
        try:
            pat = el.GetCurrentPattern(uia.UIA_TogglePatternId)
            if pat:
                tog = pat.QueryInterface(uia.IUIAutomationTogglePattern)
                st = tog.CurrentToggleState
                if st == uia.ToggleState_On:
                    return True
                if st == uia.ToggleState_Indeterminate:
                    return None
                return False
        except Exception:
            pass
    if role in ("radiobutton", "listitem", "tabitem", "treeitem"):
        try:
            pat = el.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
            if pat:
                sel = pat.QueryInterface(uia.IUIAutomationSelectionItemPattern)
                return bool(sel.CurrentIsSelected)
        except Exception:
            pass
    return None


def _is_inside_window(el, target_hwnd: int, target_pid: int, walker, win_rkey) -> bool:
    """判断焦点元素是否归属目标窗口（逐层检查 NativeWindowHandle 归属 GA_ROOT，最多上溯 32 层）。"""
    if el is None:
        return False
    cur = el
    for _ in range(32):
        rk = _get_runtime_key(cur)
        if win_rkey is not None and rk == win_rkey:
            return True
        try:
            nh = int(cur.CurrentNativeWindowHandle or 0)
            if nh:
                root_h = int(_user32.GetAncestor(nh, _GA_ROOT) or 0)
                if root_h == int(target_hwnd):
                    return True
                # 已命中另一个不同的顶层窗口则直接判否（仅对非零顶层根窗口）
                if root_h and root_h != int(target_hwnd):
                    return False
        except Exception:
            pass
        try:
            nxt = walker.GetParentElement(cur)
        except Exception:
            break
        if nxt is None:
            break
        cur = nxt
    return False


def _pick_focus_root(focused_el, walker, win_rkey):
    """若焦点为交互叶控件（如 CheckBox），上溯至最近的 Document/容器（最多 4 层）以覆盖同组控件。"""
    try:
        ct = int(focused_el.CurrentControlType)
    except Exception:
        return focused_el
    if ct not in INTERACTIVE_ROLE_MAP:
        return focused_el
    cur = focused_el
    for _ in range(4):
        try:
            parent = walker.GetParentElement(cur)
        except Exception:
            break
        if parent is None:
            break
        pk = _get_runtime_key(parent)
        if win_rkey is not None and pk == win_rkey:
            break
        try:
            pct = int(parent.CurrentControlType)
        except Exception:
            break
        cur = parent
        if pct in (uia.UIA_DocumentControlTypeId, uia.UIA_WindowControlTypeId):
            break
    return cur


def _handle_elements(automation, req: dict) -> None:
    rid = req["req_id"]
    hwnd = int(req["hwnd"])
    sw = int(req["sw"])
    sh = int(req["sh"])
    role_filter = (req.get("role") or "").strip().lower() or None
    name_filter = (req.get("name_contains") or "").strip().lower() or None
    max_depth = int(req.get("max_depth", 4))
    limit = int(req.get("limit", 100))
    timeout_s = float(req.get("timeout_s", 2.5))
    prefer_focused = bool(req.get("prefer_focused", True))

    deadline = time.monotonic() + timeout_s
    try:
        win_el = automation.ElementFromHandle(hwnd)
    except COMError as e:
        _emit({"ev": "err", "req_id": rid, "error": "uia_empty", "detail": f"ElementFromHandle 失败: {e}"})
        return
    if win_el is None:
        _emit({"ev": "err", "req_id": rid, "error": "uia_empty", "detail": "ElementFromHandle 返回空"})
        return

    walker = automation.ControlViewWalker
    win_rkey = _get_runtime_key(win_el)
    target_pid = 0
    pid_val = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
    target_pid = int(pid_val.value)

    queue = collections.deque()
    root_mode = "window"
    if prefer_focused:
        try:
            focused_el = automation.GetFocusedElement()
            if focused_el is not None and _is_inside_window(focused_el, hwnd, target_pid, walker, win_rkey):
                f_root = _pick_focus_root(focused_el, walker, win_rkey)
                fk = _get_runtime_key(f_root)
                if fk != win_rkey:
                    queue.append((f_root, 0))
                    root_mode = "focused+window"
        except Exception:
            pass
    queue.append((win_el, 0))

    visited = set()
    found = 0
    visited_count = 0
    truncated = False

    while queue:
        if time.monotonic() >= deadline:
            truncated = True
            _emit({
                "ev": "done",
                "req_id": rid,
                "truncated": True,
                "timed_out": True,
                "visited": visited_count,
                "found": found,
                "root_mode": root_mode,
            })
            return
        if found >= limit:
            truncated = True
            break
        if visited_count >= MAX_VISITED:
            truncated = True
            break

        el, depth = queue.popleft()
        rk = _get_runtime_key(el)
        if rk is not None:
            if rk in visited:
                continue
            visited.add(rk)
        visited_count += 1

        try:
            is_off = bool(el.CurrentIsOffscreen)
        except Exception:
            is_off = False
        # 非根节点若处于 offscreen，不输出也不下钻，避免扫描隐藏页签
        if depth > 0 and is_off:
            continue

        try:
            ct = int(el.CurrentControlType)
        except Exception:
            ct = 0

        role = INTERACTIVE_ROLE_MAP.get(ct)
        if role is not None and not is_off:
            if role_filter is None or role == role_filter:
                try:
                    name = el.CurrentName or ""
                except Exception:
                    name = ""
                if name_filter is None or name_filter in name.lower():
                    try:
                        br = el.CurrentBoundingRectangle
                        left, top, right, bottom = int(br.left), int(br.top), int(br.right), int(br.bottom)
                    except Exception:
                        left, top, right, bottom = 0, 0, 0, 0
                    if right > left and bottom > top and right > 0 and bottom > 0 and left < sw and top < sh:
                        try:
                            enabled = bool(el.CurrentIsEnabled)
                        except Exception:
                            enabled = True
                        rect_px = [left, top, right, bottom]
                        rect_norm = _rect_px_to_norm(rect_px, sw, sh)
                        cl = max(0, left)
                        ctop = max(0, top)
                        cr = min(sw, right)
                        cb = min(sh, bottom)
                        cx_px = (cl + cr) / 2.0
                        cy_px = (ctop + cb) / 2.0
                        nx = min(max(round(cx_px / max(1, sw - 1) * 1000), 0), 1000)
                        ny = min(max(round(cy_px / max(1, sh - 1) * 1000), 0), 1000)
                        found += 1
                        item = {
                            "id": f"e{found}",
                            "role": role,
                            "name": name,
                            "x": nx,
                            "y": ny,
                            "rect_norm": rect_norm,
                            "rect_px": rect_px,
                            "enabled": enabled,
                            "_runtime_id_hash": _runtime_id_hash(rk),
                        }
                        if role in ("checkbox", "radiobutton"):
                            item["checked"] = _read_checked_state(el, role)
                        else:
                            ck = _read_checked_state(el, role)
                            if ck is not None:
                                item["checked"] = ck
                        _emit({"ev": "el", "req_id": rid, "el": item})
                        if found >= limit:
                            truncated = True
                            break

        if depth < max_depth:
            try:
                child = walker.GetFirstChildElement(el)
            except Exception:
                child = None
            while child is not None:
                if time.monotonic() >= deadline:
                    truncated = True
                    _emit({
                        "ev": "done",
                        "req_id": rid,
                        "truncated": True,
                        "timed_out": True,
                        "visited": visited_count,
                        "found": found,
                        "root_mode": root_mode,
                    })
                    return
                queue.append((child, depth + 1))
                try:
                    child = walker.GetNextSiblingElement(child)
                except Exception:
                    break

    _emit({
        "ev": "done",
        "req_id": rid,
        "truncated": truncated,
        "timed_out": False,
        "visited": visited_count,
        "found": found,
        "root_mode": root_mode,
    })


def _find_element_by_runtime_id_hash(automation, hwnd: int, target_hash: str, max_depth: int, timeout_s: float):
    """在目标窗口内按 runtime_id_hash 有界精确查找元素（绝不按坐标或模糊名称回退）。"""
    if not _user32.IsWindow(hwnd):
        return None, ("window_not_found", f"窗口句柄不存在: {hwnd}")
    deadline = time.monotonic() + timeout_s
    try:
        win_el = automation.ElementFromHandle(hwnd)
    except COMError as e:
        return None, ("stale_element_ref", f"ElementFromHandle 失败: {e}")
    if win_el is None:
        return None, ("stale_element_ref", "ElementFromHandle 返回空")

    walker = automation.ControlViewWalker
    win_rkey = _get_runtime_key(win_el)
    pid_val = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
    target_pid = int(pid_val.value)

    queue = collections.deque()
    try:
        focused_el = automation.GetFocusedElement()
        if focused_el is not None and _is_inside_window(focused_el, hwnd, target_pid, walker, win_rkey):
            f_root = _pick_focus_root(focused_el, walker, win_rkey)
            fk = _get_runtime_key(f_root)
            if fk != win_rkey:
                queue.append((f_root, 0))
    except Exception:
        pass
    queue.append((win_el, 0))

    visited = set()
    visited_count = 0
    max_visited = 2500

    while queue:
        if time.monotonic() >= deadline:
            return None, ("uia_timeout", "查找 element_ref 超时")
        if visited_count >= max_visited:
            break
        el, depth = queue.popleft()
        rk = _get_runtime_key(el)
        if rk is not None:
            if rk in visited:
                continue
            visited.add(rk)
            if _runtime_id_hash(rk) == target_hash:
                return el, None
        visited_count += 1
        if depth < max_depth:
            try:
                child = walker.GetFirstChildElement(el)
            except Exception:
                child = None
            while child is not None:
                if time.monotonic() >= deadline:
                    return None, ("uia_timeout", "查找 element_ref 超时")
                queue.append((child, depth + 1))
                try:
                    child = walker.GetNextSiblingElement(child)
                except Exception:
                    break
    return None, ("stale_element_ref", "目标窗口中未找到匹配 runtime_id_hash 的元素")


def _handle_probe(automation, req: dict) -> None:
    """非阻塞 WM_GETOBJECT 预热探针（仅在子进程 worker 中以 SendMessageTimeoutW 执行）。"""
    rid = req["req_id"]
    hwnd = int(req["hwnd"])
    timeout_ms = int(req.get("timeout_ms", 1000))
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    t0 = time.monotonic()

    if not _user32.IsWindow(hwnd):
        _emit({"ev": "err", "req_id": rid, "error": "window_not_found", "detail": f"窗口句柄不存在: {hwnd}"})
        return

    res_val = ctypes.c_size_t(0)
    rem_ms = max(50, int((deadline - time.monotonic()) * 1000))
    ctypes.set_last_error(0)
    ok_msg = _user32.SendMessageTimeoutW(
        hwnd,
        _WM_GETOBJECT,
        0,
        _OBJID_CLIENT,
        _SMTO_ABORTIFHUNG | _SMTO_BLOCK,
        rem_ms,
        ctypes.byref(res_val),
    )
    last_err = ctypes.get_last_error()
    wm_ok = bool(ok_msg)
    if not wm_ok and (last_err == _ERROR_TIMEOUT or time.monotonic() >= deadline):
        _emit({
            "ev": "probe_done",
            "req_id": rid,
            "hwnd": hwnd,
            "state": "timeout",
            "wm_getobject_ok": False,
            "root_accessible": False,
            "interactive_sample_count": 0,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        })
        return

    if time.monotonic() >= deadline:
        _emit({
            "ev": "probe_done",
            "req_id": rid,
            "hwnd": hwnd,
            "state": "timeout",
            "wm_getobject_ok": wm_ok,
            "root_accessible": False,
            "interactive_sample_count": 0,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        })
        return

    try:
        win_el = automation.ElementFromHandle(hwnd)
    except COMError:
        win_el = None

    if win_el is None:
        _emit({
            "ev": "probe_done",
            "req_id": rid,
            "hwnd": hwnd,
            "state": "timeout" if time.monotonic() >= deadline else "empty",
            "wm_getobject_ok": wm_ok,
            "root_accessible": False,
            "interactive_sample_count": 0,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        })
        return

    # 有界检查是否存在至少一个可见非零矩形的可交互子控件
    walker = automation.ControlViewWalker
    win_rkey = _get_runtime_key(win_el)
    pid_val = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
    target_pid = int(pid_val.value)
    queue = collections.deque()
    try:
        focused_el = automation.GetFocusedElement()
        if focused_el is not None and _is_inside_window(focused_el, hwnd, target_pid, walker, win_rkey):
            f_root = _pick_focus_root(focused_el, walker, win_rkey)
            fk = _get_runtime_key(f_root)
            if fk != win_rkey:
                queue.append((f_root, 0))
    except Exception:
        pass
    queue.append((win_el, 0))

    visited = set()
    visited_count = 0
    interactive_count = 0
    timed_out = False
    while queue and visited_count < 400:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        el, depth = queue.popleft()
        rk = _get_runtime_key(el)
        if rk is not None:
            if rk in visited:
                continue
            visited.add(rk)
        visited_count += 1
        try:
            is_off = bool(el.CurrentIsOffscreen)
        except Exception:
            is_off = False
        if depth > 0 and is_off:
            continue
        if depth > 0:
            try:
                ct = int(el.CurrentControlType)
            except Exception:
                ct = 0
            if ct in INTERACTIVE_ROLE_MAP and not is_off:
                rect = _read_element_rect_px(el)
                if rect[2] > rect[0] and rect[3] > rect[1]:
                    interactive_count += 1
                    if interactive_count >= 1:
                        break
        if depth < 6:
            try:
                child = walker.GetFirstChildElement(el)
            except Exception:
                child = None
            while child is not None:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                queue.append((child, depth + 1))
                try:
                    child = walker.GetNextSiblingElement(child)
                except Exception:
                    break
            if timed_out:
                break

    if interactive_count > 0:
        state = "ready"
    elif timed_out:
        state = "timeout"
    else:
        state = "empty"

    _emit({
        "ev": "probe_done",
        "req_id": rid,
        "hwnd": hwnd,
        "state": state,
        "wm_getobject_ok": wm_ok,
        "root_accessible": True,
        "interactive_sample_count": interactive_count,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
    })


def _handle_invoke(automation, req: dict) -> None:
    """按 runtime_id_hash 精确执行 UIA InvokePattern.Invoke()（严格 0 次自动重试）。"""
    rid = req["req_id"]
    hwnd = int(req["hwnd"])
    target_hash = str(req["runtime_id_hash"])
    timeout_s = float(req.get("timeout_s", 1.5))
    max_depth = int(req.get("max_depth", 8))

    el, ferr = _find_element_by_runtime_id_hash(automation, hwnd, target_hash, max_depth, max(0.2, timeout_s * 0.65))
    if ferr:
        _emit({"ev": "err", "req_id": rid, "error": ferr[0], "detail": ferr[1]})
        return

    try:
        enabled = bool(el.CurrentIsEnabled)
    except Exception:
        enabled = True
    if not enabled:
        _emit({"ev": "err", "req_id": rid, "error": "pattern_unsupported", "detail": "目标控件当前处于禁用状态"})
        return

    try:
        pat = el.GetCurrentPattern(uia.UIA_InvokePatternId)
        inv = pat.QueryInterface(uia.IUIAutomationInvokePattern) if pat else None
    except Exception:
        inv = None
    if inv is None:
        _emit({"ev": "err", "req_id": rid, "error": "pattern_unsupported", "detail": "目标控件不支持 InvokePattern"})
        return

    before_state = _read_element_state(el)
    rect_px = _read_element_rect_px(el)
    try:
        inv.Invoke()
    except COMError as e:
        _emit({"ev": "err", "req_id": rid, "error": "pattern_unsupported", "detail": f"Invoke 调用失败: {e}"})
        return
    except Exception as e:
        _emit({"ev": "err", "req_id": rid, "error": "uia_worker_error", "detail": f"Invoke 异常: {e}"})
        return

    # 短等 UIA 属性刷新后读取执行后状态
    time.sleep(0.08)
    vanished = False
    after_state = {}
    try:
        # 检查控件是否仍在树中且可访问
        _ = el.GetRuntimeId()
        after_state = _read_element_state(el)
    except Exception:
        vanished = True

    _emit({
        "ev": "invoke_done",
        "req_id": rid,
        "before_state": before_state,
        "after_state": after_state,
        "rect_px": rect_px,
        "vanished": vanished,
    })


def _handle_set_value(automation, req: dict) -> None:
    """按 runtime_id_hash 精确执行 UIA ValuePattern.SetValue()（密码框 403 硬拒，0 次重试，不回显明文）。"""
    rid = req["req_id"]
    hwnd = int(req["hwnd"])
    target_hash = str(req["runtime_id_hash"])
    value = req["value"]
    timeout_s = float(req.get("timeout_s", 1.5))
    max_depth = int(req.get("max_depth", 8))

    el, ferr = _find_element_by_runtime_id_hash(automation, hwnd, target_hash, max_depth, max(0.2, timeout_s * 0.65))
    if ferr:
        _emit({"ev": "err", "req_id": rid, "error": ferr[0], "detail": ferr[1]})
        return

    # 铁律：执行任何读取/写入前必须先查 IsPassword，命中即硬拒且不触碰 value
    if _safe_is_password(el):
        _emit({"ev": "err", "req_id": rid, "error": "password_field_blocked", "detail": "检测到密码框（IsPassword=True），禁止 UIA set_value 与任何降级"})
        return

    try:
        pat = el.GetCurrentPattern(uia.UIA_ValuePatternId)
        vp = pat.QueryInterface(uia.IUIAutomationValuePattern) if pat else None
    except Exception:
        vp = None
    if vp is None:
        _emit({"ev": "err", "req_id": rid, "error": "pattern_unsupported", "detail": "目标控件不支持 ValuePattern"})
        return

    try:
        is_readonly = bool(vp.CurrentIsReadOnly)
    except Exception:
        is_readonly = False
    if is_readonly:
        _emit({"ev": "err", "req_id": rid, "error": "value_readonly", "detail": "目标控件为只读（IsReadOnly=True）"})
        return

    rect_px = _read_element_rect_px(el)
    try:
        vp.SetValue(value)
    except COMError as e:
        _emit({"ev": "err", "req_id": rid, "error": "pattern_unsupported", "detail": f"SetValue 调用失败: {e}"})
        return
    except Exception as e:
        _emit({"ev": "err", "req_id": rid, "error": "uia_worker_error", "detail": f"SetValue 异常: {e}"})
        return

    time.sleep(0.05)
    # 读回校验（严禁将 value 或 actual 明文回传或写入日志）
    if _safe_is_password(el):
        _emit({"ev": "err", "req_id": rid, "error": "password_field_blocked", "detail": "写入后检测到密码属性变更，已终止校验"})
        return
    value_matched = False
    actual_len = -1
    try:
        actual = vp.CurrentValue
        actual_str = "" if actual is None else str(actual)
        actual_len = len(actual_str)
        value_matched = (actual_str == value)
    except Exception:
        value_matched = False

    _emit({
        "ev": "set_value_done",
        "req_id": rid,
        "rect_px": rect_px,
        "value_matched": value_matched,
        "expected_len": len(value),
        "actual_len": actual_len,
    })


def main() -> None:
    try:
        automation = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    except Exception as e:
        _emit({"ev": "fatal", "detail": f"CUIAutomation 初始化失败: {e}"})
        return

    _emit({"ev": "ready"})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            _emit({"ev": "err", "req_id": None, "error": "bad_request", "detail": str(e)})
            continue
        cmd = req.get("cmd")
        if cmd == "ping":
            _emit({"ev": "pong"})
        elif cmd == "shutdown":
            _emit({"ev": "bye"})
            return
        elif cmd == "elements":
            try:
                _handle_elements(automation, req)
            except Exception as e:
                _emit({"ev": "err", "req_id": req.get("req_id"), "error": "uia_worker_error", "detail": str(e)})
        elif cmd == "probe":
            try:
                _handle_probe(automation, req)
            except Exception as e:
                _emit({"ev": "err", "req_id": req.get("req_id"), "error": "uia_worker_error", "detail": str(e)})
        elif cmd == "invoke":
            try:
                _handle_invoke(automation, req)
            except Exception as e:
                _emit({"ev": "err", "req_id": req.get("req_id"), "error": "uia_worker_error", "detail": str(e)})
        elif cmd == "set_value":
            try:
                _handle_set_value(automation, req)
            except Exception as e:
                _emit({"ev": "err", "req_id": req.get("req_id"), "error": "uia_worker_error", "detail": str(e)})
        else:
            _emit({"ev": "err", "req_id": req.get("req_id"), "error": "unknown_cmd", "detail": str(cmd)})


if __name__ == "__main__":
    main()
