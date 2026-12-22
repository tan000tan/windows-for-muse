"""M4 纯只读应用探测脚本（零写操作、零键鼠注入、零截图落盘、隐私字段脱敏）。
用法：
  python scripts/probe_m4_app.py <label> [--redact-title]
"""

import argparse
import base64
import io
import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

from PIL import Image, ImageStat

BASE_URL = "http://127.0.0.1:8765"
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_PATH = os.path.join(ROOT_DIR, "token.txt")


def _load_token() -> str:
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        return f.read().strip()


def _req_json(method: str, path: str, tok: str, body=None, timeout: float = 12.0) -> tuple:
    t0 = time.perf_counter()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"X-Token": tok}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return r.status, json.loads(r.read().decode("utf-8")), ms
    except urllib.error.HTTPError as e:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return e.code, json.loads(e.read().decode("utf-8")), ms


def _req_bytes(path: str, tok: str, timeout: float = 10.0) -> tuple:
    t0 = time.perf_counter()
    req = urllib.request.Request(BASE_URL + path, headers={"X-Token": tok}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return r.status, r.read(), ms
    except urllib.error.HTTPError as e:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return e.code, e.read(), ms


def _image_metrics_from_bytes(raw: bytes) -> dict:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    stat = ImageStat.Stat(img)
    return {
        "bytes": len(raw),
        "size": list(img.size),
        "mean_rgb": [round(x, 1) for x in stat.mean],
        "stddev_rgb": [round(x, 1) for x in stat.stddev],
        "readable_non_uniform": any(s > 2.0 for s in stat.stddev),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("label", help="探测应用标签（wechat / epic / solidworks）")
    parser.add_argument("--redact-title", action="store_true", help="脱敏窗口标题原文")
    args = parser.parse_args()

    tok = _load_token()
    out = {"label": args.label, "health_before": {}, "foreground_window": {}, "uia_probe": {}, "elements": {}, "concurrent_health": {}, "shot_grid": {}, "crop": {}, "health_after": {}}

    _, hb, hb_ms = _req_json("GET", "/health", tok)
    out["health_before"] = {
        "ms": hb_ms,
        "rss_mb": (hb.get("memory") or {}).get("rss_mb"),
        "todesk_service_running": hb.get("todesk_service_running"),
        "fg_app": (hb.get("foreground_window") or {}).get("app"),
        "fg_handle": (hb.get("foreground_window") or {}).get("handle"),
    }
    fg = hb.get("foreground_window") or {}
    out["foreground_window"] = {
        "handle": fg.get("handle"),
        "app": fg.get("app"),
        "title": "[REDACTED]" if args.redact_title else fg.get("title"),
        "rect_norm": fg.get("rect_norm"),
        "rect_px": fg.get("rect_px"),
    }

    _, wins, w_ms = _req_json("GET", "/windows", tok)
    out["windows_count"] = len(wins.get("windows", []))
    out["windows_ms"] = w_ms

    # UIA 预热探针
    probe_body = {"timeout_ms": 1500}
    if fg.get("handle"):
        probe_body["hwnd"] = fg.get("handle")
    st_p, res_p, p_ms = _req_json("POST", "/uia/probe", tok, probe_body)
    out["uia_probe"] = {
        "http": st_p,
        "ms": p_ms,
        "state": res_p.get("state"),
        "wm_getobject_ok": res_p.get("wm_getobject_ok"),
        "root_accessible": res_p.get("root_accessible"),
        "error": res_p.get("error"),
    }

    # 并发 /health 采样线程，测量 /elements 阻塞影响
    stop_evt = threading.Event()
    health_samples = []

    def _poll_health():
        while not stop_evt.is_set():
            try:
                st, h_res, h_ms = _req_json("GET", "/health", tok, timeout=5.0)
                health_samples.append({"http": st, "ms": h_ms, "ok": bool(h_res.get("ok"))})
            except Exception as exc:
                health_samples.append({"http": 0, "ms": None, "ok": False, "err": type(exc).__name__})
            time.sleep(0.15)

    t = threading.Thread(target=_poll_health, daemon=True)
    t.start()
    st_e, res_e, e_ms = _req_json("GET", "/elements?max_depth=6&limit=200", tok, timeout=15.0)
    stop_evt.set()
    t.join(timeout=2.0)

    els = res_e.get("elements") or []
    role_dist = dict(Counter(el.get("role") or "unknown" for el in els))
    out["elements"] = {
        "http": st_e,
        "ms": e_ms,
        "ok": res_e.get("ok"),
        "error": res_e.get("error"),
        "count": len(els),
        "truncated": res_e.get("truncated"),
        "role_distribution": role_dist,
    }
    ok_ms = [s["ms"] for s in health_samples if s.get("ok") and s.get("ms") is not None]
    out["concurrent_health"] = {
        "samples": len(health_samples),
        "all_ok": all(s.get("ok") for s in health_samples) if health_samples else False,
        "avg_ms": round(sum(ok_ms) / len(ok_ms), 2) if ok_ms else None,
        "max_ms": max(ok_ms) if ok_ms else None,
    }

    # 内存态 GET /shot?grid=1
    st_s, raw_s, s_ms = _req_bytes("/shot?grid=1", tok)
    if st_s == 200:
        out["shot_grid"] = {"http": st_s, "ms": s_ms, **_image_metrics_from_bytes(raw_s)}
    else:
        out["shot_grid"] = {"http": st_s, "ms": s_ms}

    # 内存态 GET /crop
    st_c, res_c, c_ms = _req_json("GET", "/crop?x=500&y=500&w=250&h=250&scale=2", tok)
    if st_c == 200 and res_c.get("image_b64"):
        raw_c = base64.b64decode(res_c["image_b64"])
        out["crop"] = {"http": st_c, "ms": c_ms, "rect_norm": res_c.get("rect_norm"), **_image_metrics_from_bytes(raw_c)}
    else:
        out["crop"] = {"http": st_c, "ms": c_ms, "error": res_c.get("error")}

    _, ha, ha_ms = _req_json("GET", "/health", tok)
    out["health_after"] = {
        "ms": ha_ms,
        "rss_mb": (ha.get("memory") or {}).get("rss_mb"),
    }

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
