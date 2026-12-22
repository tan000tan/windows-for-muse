"""M3 实测项 2：双屏 DPI 条件触发检查 + 多屏数学换算与单屏校准验证（纯只读）。"""

import json
import os
import urllib.request

BASE_URL = "http://127.0.0.1:8765"
TOKEN_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "token.txt")


def _load_token() -> str:
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        return f.read().strip()


def _get(path: str, tok: str) -> dict:
    req = urllib.request.Request(BASE_URL + path, headers={"X-Token": tok})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def norm_to_px(x_norm: float, y_norm: float, sw: int, sh: int) -> tuple:
    """与 agent.py to_pixel 一致的 0-1000 归一化到物理像素映射。"""
    px = int(round((x_norm / 1000.0) * max(1, sw - 1)))
    py = int(round((y_norm / 1000.0) * max(1, sh - 1)))
    return px, py


def px_to_norm(px: int, py: int, sw: int, sh: int) -> tuple:
    nx = round((px / max(1, sw - 1)) * 1000.0, 2)
    ny = round((py / max(1, sh - 1)) * 1000.0, 2)
    return nx, ny


def main():
    tok = _load_token()
    health = _get("/health", tok)
    displays = _get("/displays", tok)
    disp_list = displays.get("displays", [])
    disp_count = len(disp_list)

    result = {
        "displays_count": disp_count,
        "dpi_aware": health.get("dpi_aware"),
        "displays": disp_list,
        "dual_display_live_status": "SKIPPED (skipped_single_display)" if disp_count < 2 else "READY",
        "single_display_calibration": {},
        "multi_dpi_math_checks": [],
    }

    if disp_list:
        primary = disp_list[0]
        rx0, ry0, rx1, ry1 = primary["rect_px"]
        sw, sh = rx1 - rx0, ry1 - ry0
        screen_w, screen_h = health["screen"]
        # 校验 /health screen 与 /displays 主屏 rect_px 一致性及往返误差
        samples = [(0, 0), (500, 500), (1000, 1000), (250, 750)]
        max_roundtrip_err_px = 0.0
        for nx, ny in samples:
            px, py = norm_to_px(nx, ny, sw, sh)
            rnx, rny = px_to_norm(px, py, sw, sh)
            rpx, rpy = norm_to_px(rnx, rny, sw, sh)
            err = max(abs(rpx - px), abs(rpy - py))
            max_roundtrip_err_px = max(max_roundtrip_err_px, err)

        result["single_display_calibration"] = {
            "health_screen": [screen_w, screen_h],
            "primary_rect_px": primary["rect_px"],
            "primary_rect_norm": primary["rect_norm"],
            "dpi_scale": primary["dpi_scale"],
            "screen_match": ([sw, sh] == [screen_w, screen_h]),
            "max_roundtrip_err_px": max_roundtrip_err_px,
            "status": "PASS" if ([sw, sh] == [screen_w, screen_h] and max_roundtrip_err_px <= 1.0) else "FAIL",
        }

    # 多屏不同 DPI（100% 1920x1080 主屏 + 150% 2560x1440 副屏右置）纯数学换算校验
    primary_w, primary_h = 1920, 1080
    virtual_monitors = [
        {"name": "Primary_100pct", "rect_px": [0, 0, 1920, 1080], "dpi_scale": 1.0},
        {"name": "Secondary_150pct", "rect_px": [1920, 0, 4480, 1440], "dpi_scale": 1.5},
    ]
    for m in virtual_monitors:
        x0, y0, x1, y1 = m["rect_px"]
        rn = [
            round(x0 * 1000.0 / primary_w, 2),
            round(y0 * 1000.0 / primary_h, 2),
            round(x1 * 1000.0 / primary_w, 2),
            round(y1 * 1000.0 / primary_h, 2),
        ]
        # 从 rect_norm 还原中心物理像素并对比真实物理中心
        cx_real = (x0 + x1) / 2.0
        cy_real = (y0 + y1) / 2.0
        cx_norm = (rn[0] + rn[2]) / 2.0
        cy_norm = (rn[1] + rn[3]) / 2.0
        cx_back = cx_norm * primary_w / 1000.0
        cy_back = cy_norm * primary_h / 1000.0
        err_px = round(max(abs(cx_back - cx_real), abs(cy_back - cy_real)), 3)
        result["multi_dpi_math_checks"].append({
            "monitor": m["name"],
            "dpi_scale": m["dpi_scale"],
            "rect_px": m["rect_px"],
            "rect_norm": rn,
            "center_roundtrip_err_px": err_px,
            "within_3px": err_px <= 3.0,
        })

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
