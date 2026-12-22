"""M3 实测项 3：ToDesk 共存实测（停止态基线 / 运行态三通道 / 恢复核对）。
用法：
  python scripts/verify_m3_todesk_step.py baseline
  python scripts/verify_m3_todesk_step.py running
  python scripts/verify_m3_todesk_step.py restored
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE_URL = "http://127.0.0.1:8765"
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_PATH = os.path.join(ROOT_DIR, "token.txt")
FIXTURE_URL = "file:///D:/software/windows-for-muse/tests/fixtures/virtual_list.html"
FIXTURE_TITLE_KEY = "M2 虚拟列表夹具"


def _load_token() -> str:
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        return f.read().strip()


def _req(method: str, path: str, tok: str, body=None) -> tuple:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"X-Token": tok}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _find_fixture_window(tok: str):
    st, res = _req("GET", "/windows", tok)
    if st != 200 or not res.get("ok"):
        return None
    for w in res.get("windows", []):
        if FIXTURE_TITLE_KEY in (w.get("title") or ""):
            return w
    return None


def _ensure_fixture_window(tok: str):
    win = _find_fixture_window(tok)
    if win is None:
        edge_candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ]
        edge_exe = next((p for p in edge_candidates if os.path.exists(p)), "msedge")
        subprocess.Popen([edge_exe, "--new-window", FIXTURE_URL], shell=False)
        for _ in range(15):
            time.sleep(0.4)
            win = _find_fixture_window(tok)
            if win is not None:
                break
    if win is not None:
        _req("POST", "/activate_window", tok, {"handle": win["handle"]})
        time.sleep(0.35)
        win = _find_fixture_window(tok)
    return win


def _find_any_action_button(elements: list, prefer_label=None):
    if prefer_label:
        for el in elements:
            if el.get("role") == "button" and prefer_label in (el.get("name") or ""):
                return el
    for el in elements:
        if el.get("role") == "button" and "操作 #" in (el.get("name") or ""):
            return el
    return None


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "baseline"
    tok = _load_token()
    out = {"mode": mode, "health": {}, "channels": {}, "scroll_anchor_check": {}}

    st_h, h = _req("GET", "/health", tok)
    out["health"] = {
        "http": st_h,
        "ok": h.get("ok"),
        "todesk": h.get("todesk"),
        "todesk_service_running": h.get("todesk_service_running"),
    }

    win = _ensure_fixture_window(tok)
    if win is None:
        out["error"] = "fixture_window_not_found"
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    out["window"] = {"handle": win["handle"], "title": win["title"], "rect_norm": win["rect_norm"]}

    # 先点击列表第一行区域聚焦网页容器并滚回顶部
    _req("POST", "/click", tok, {"x": 300, "y": 220})
    time.sleep(0.2)
    _req("POST", "/scroll", tok, {"amount": 10, "x": 300, "y": 220})
    time.sleep(0.3)

    # 1. click 通道：查找可见 "操作 #" 按钮并用局部 diff verify 点击
    st_e1, e1 = _req("GET", "/elements?max_depth=6&limit=200", tok)
    btn_click = _find_any_action_button(e1.get("elements", []), None) if st_e1 == 200 else None
    clicked_name = None
    if btn_click:
        clicked_name = btn_click.get("name")
        rn = btn_click["rect_norm"]
        cx = (rn[0] + rn[2]) / 2.0
        cy = (rn[1] + rn[3]) / 2.0
        # 状态栏区域位于头部顶栏右半边
        hdr_reg = [500, 60, 980, 150]
        st_clk, res_clk = _req(
            "POST",
            "/click",
            tok,
            {"x": cx, "y": cy, "verify": {"diff": True, "region": hdr_reg, "wait_ms": 250}},
        )
        out["channels"]["click"] = {
            "target": clicked_name,
            "http": st_clk,
            "ok": res_clk.get("ok"),
            "error": res_clk.get("error"),
            "verify": res_clk.get("verify"),
            "ui_effective": bool(res_clk.get("ok") and res_clk.get("verify", {}).get("ok")),
        }
    else:
        out["channels"]["click"] = {"ok": False, "error": "action_button_not_found", "elements_http": st_e1}

    # 2. invoke 通道：UIA Invoke 另一个不同编号的 "操作 #" 按钮
    st_e2, e2 = _req("GET", "/elements?max_depth=6&limit=200", tok)
    btn_inv = None
    if st_e2 == 200:
        for el in e2.get("elements", []):
            if el.get("role") == "button" and "操作 #" in (el.get("name") or "") and el.get("name") != clicked_name:
                btn_inv = el
                break
    if btn_inv and btn_inv.get("element_ref"):
        hdr_reg2 = [500, 60, 980, 150]
        st_inv, res_inv = _req(
            "POST",
            "/uia/invoke",
            tok,
            {
                "element_ref": btn_inv["element_ref"],
                "verify": {"mode": "region_diff", "diff_region": hdr_reg2},
            },
        )
        out["channels"]["invoke"] = {
            "target": btn_inv.get("name"),
            "http": st_inv,
            "ok": res_inv.get("ok"),
            "error": res_inv.get("error"),
            "verify_passed": res_inv.get("verify_passed"),
            "diff_ratio": res_inv.get("diff_ratio"),
            "ui_effective": bool(res_inv.get("ok") and res_inv.get("verify_passed")),
        }
    else:
        out["channels"]["invoke"] = {"ok": False, "error": "btn_inv_or_ref_not_found", "elements_http": st_e2}

    # 3. type 通道：SendInput Unicode 注入
    st_typ, res_typ = _req("POST", "/type", tok, {"text": "M3测试"})
    out["channels"]["type"] = {
        "http": st_typ,
        "ok": res_typ.get("ok"),
        "error": res_typ.get("error"),
        "ui_effective": bool(st_typ == 200 and res_typ.get("ok")),
    }

    # 4. baseline 模式下核对一次 M2 滚动锚点 + scroll_epoch + stale_element_ref
    if mode == "baseline" and btn_inv and btn_inv.get("element_ref"):
        old_ref = btn_inv["element_ref"]
        rn2 = btn_inv["rect_norm"]
        sx = round((rn2[0] + rn2[2]) / 2.0, 1)
        sy = round((rn2[1] + rn2[3]) / 2.0, 1)
        ax1 = 50
        ay1 = max(50, int(sy - 20))
        ax2 = 950
        ay2 = min(900, int(sy + 140))
        st_scr, res_scr = _req(
            "POST",
            "/scroll",
            tok,
            {
                "amount": -4,
                "x": sx,
                "y": sy,
                "anchor_region": [ax1, ay1, ax2, ay2],
                "anchor_threshold": 0.005,
                "max_drift_threshold": 0.9,
            },
        )
        st_stale, res_stale = _req(
            "POST",
            "/uia/invoke",
            tok,
            {"element_ref": old_ref, "verify": {"mode": "auto"}},
        )
        out["scroll_anchor_check"] = {
            "scroll_http": st_scr,
            "scroll_ok": res_scr.get("ok"),
            "anchor_status": res_scr.get("anchor_status"),
            "diff_ratio": res_scr.get("diff_ratio"),
            "old_scroll_epoch": old_ref.get("scroll_epoch"),
            "new_scroll_epoch": res_scr.get("scroll_epoch"),
            "stale_invoke_http": st_stale,
            "stale_invoke_error": res_stale.get("error"),
        }

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
