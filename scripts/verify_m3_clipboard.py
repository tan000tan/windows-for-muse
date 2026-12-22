"""M3 实测项 1：剪贴板恢复实测（阶段 A 纯文本 + 阶段 B 内存 PNG 与 CF_HDROP）。
严禁打印 token 或任何真实剪贴板原文，仅记录格式、长度与 SHA-256 前 8 位。
"""

import base64
import ctypes
import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.request

from PIL import Image

BASE_URL = "http://127.0.0.1:8765"
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_PATH = os.path.join(ROOT_DIR, "token.txt")
TRANSFER_DIR = os.path.join(ROOT_DIR, "transfer")
AGENT_LOG_PATH = os.path.join(ROOT_DIR, "agent.log")


def _load_token() -> str:
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        return f.read().strip()


def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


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


def _win32_set_unicode_text(text: str) -> bool:
    """模拟外部进程直接改写系统剪贴板文本。"""
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = (ctypes.c_void_p,)
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    u32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
    u32.SetClipboardData.restype = ctypes.c_void_p

    raw = (text + "\0").encode("utf-16-le")
    for _ in range(3):
        if u32.OpenClipboard(0):
            try:
                u32.EmptyClipboard()
                h = k32.GlobalAlloc(0x0002, len(raw))
                ptr = k32.GlobalLock(h)
                ctypes.memmove(ptr, raw, len(raw))
                k32.GlobalUnlock(h)
                u32.SetClipboardData(13, h)
                return True
            finally:
                u32.CloseClipboard()
        time.sleep(0.05)
    return False


def main():
    tok = _load_token()
    report = {"gate": {}, "stage_a": {}, "stage_b": {}, "final_restore": {}}

    # 1. 前置闸门：只读获取原剪贴板
    st0, cb0 = _req("GET", "/clipboard", tok)
    if st0 != 200 or not cb0.get("ok") or not isinstance(cb0.get("text"), str):
        report["gate"] = {"status": "SKIPPED (clipboard_not_confirmably_recoverable)", "http": st0, "error": cb0.get("error")}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    orig_text = cb0["text"]
    orig_len = len(orig_text)
    orig_sha8 = _sha8(orig_text)
    report["gate"] = {"status": "PASS", "orig_len": orig_len, "orig_sha256_8": orig_sha8}

    # 2. 阶段 A1：中文短文本（含空格、数字、标点）写入 + 自动恢复
    sample_zh = "测试 M3 剪贴板恢复：123456，Hello World！"
    st_a1, res_a1 = _req("POST", "/clipboard", tok, {"text": sample_zh, "restore_after_ms": 600})
    time.sleep(1.1)
    st_a1_chk, cb_a1 = _req("GET", "/clipboard", tok)
    a1_sha8 = _sha8(cb_a1.get("text", "")) if st_a1_chk == 200 else None
    report["stage_a"]["chinese_short_restore"] = {
        "write_http": st_a1,
        "write_ok": res_a1.get("ok"),
        "restored_http": st_a1_chk,
        "restored_len": len(cb_a1.get("text", "")) if st_a1_chk == 200 else None,
        "restored_sha256_8": a1_sha8,
        "status": "PASS" if (st_a1 == 200 and a1_sha8 == orig_sha8) else "FAIL",
    }

    # 3. 阶段 A2：长文本 (>=2000 字) 写入 + 自动恢复
    long_text = ("M3长文本恢复校验_0123456789，" * 130)[:2400]
    st_a2, res_a2 = _req("POST", "/clipboard", tok, {"text": long_text, "restore_after_ms": 600})
    time.sleep(1.1)
    st_a2_chk, cb_a2 = _req("GET", "/clipboard", tok)
    a2_sha8 = _sha8(cb_a2.get("text", "")) if st_a2_chk == 200 else None
    report["stage_a"]["long_text_restore"] = {
        "payload_len": len(long_text),
        "write_http": st_a2,
        "write_ok": res_a2.get("ok"),
        "restored_http": st_a2_chk,
        "restored_len": len(cb_a2.get("text", "")) if st_a2_chk == 200 else None,
        "restored_sha256_8": a2_sha8,
        "status": "PASS" if (st_a2 == 200 and a2_sha8 == orig_sha8) else "FAIL",
    }

    # 4. 阶段 A3：恢复窗口内外部主动改写剪贴板 -> 服务端应放弃覆盖并记录 clipboard_overwritten
    log_pos_before = os.path.getsize(AGENT_LOG_PATH) if os.path.exists(AGENT_LOG_PATH) else 0
    st_a3, res_a3 = _req("POST", "/clipboard", tok, {"text": "temporary_before_overwrite", "restore_after_ms": 1000})
    time.sleep(0.25)
    ext_text = "external_user_modified_content_m3"
    ext_ok = _win32_set_unicode_text(ext_text)
    time.sleep(1.1)
    st_a3_chk, cb_a3 = _req("GET", "/clipboard", tok)
    a3_sha8 = _sha8(cb_a3.get("text", "")) if st_a3_chk == 200 else None
    ext_sha8 = _sha8(ext_text)
    log_tail = ""
    if os.path.exists(AGENT_LOG_PATH):
        with open(AGENT_LOG_PATH, "r", encoding="utf-8", errors="replace") as lf:
            lf.seek(log_pos_before)
            log_tail = lf.read()
    overwritten_logged = ("clipboard_overwritten" in log_tail)
    report["stage_a"]["external_overwrite_protection"] = {
        "write_http": st_a3,
        "external_write_ok": ext_ok,
        "after_wait_sha256_8": a3_sha8,
        "expected_external_sha256_8": ext_sha8,
        "preserved_external_content": (a3_sha8 == ext_sha8),
        "overwritten_logged": overwritten_logged,
        "status": "PASS" if (ext_ok and a3_sha8 == ext_sha8) else "FAIL",
    }

    # 恢复回原文本后再进阶段 B
    _req("POST", "/clipboard", tok, {"text": orig_text})
    time.sleep(0.15)
    _, cb_mid = _req("GET", "/clipboard", tok)
    mid_sha8 = _sha8(cb_mid.get("text", ""))
    stage_a_all_pass = all(v["status"] == "PASS" for v in report["stage_a"].values()) and (mid_sha8 == orig_sha8)

    if not stage_a_all_pass:
        report["stage_b"]["status"] = "SKIPPED (stage_a_not_all_pass)"
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    # 5. 阶段 B1：内存 PNG 图片写入 + 恢复原文本
    img = Image.new("RGB", (16, 16), (40, 140, 220))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    st_b1, res_b1 = _req(
        "POST",
        "/clipboard/formats",
        tok,
        {
            "items": {"image_png_b64": png_b64},
            "capture_snapshot": True,
            "snapshot_ttl_ms": 3000,
        },
    )
    report["stage_b"]["memory_png"] = {
        "http": st_b1,
        "ok": res_b1.get("ok"),
        "applied_formats": res_b1.get("applied_formats"),
        "snapshot_id_present": bool(res_b1.get("snapshot_id")),
        "status": "PASS" if (st_b1 == 200 and res_b1.get("ok")) else "FAIL",
    }

    # 6. 阶段 B2：transfer\ 临时文件 CF_HDROP 写入（含两阶段 confirm_token）+ 清理临时文件 + 恢复原文本
    tmp_file = os.path.join(TRANSFER_DIR, "m3_clip_test.txt")
    os.makedirs(TRANSFER_DIR, exist_ok=True)
    with open(tmp_file, "w", encoding="utf-8") as tf:
        tf.write("m3 cf_hdrop test")
    try:
        st_b2_req, res_b2_req = _req(
            "POST",
            "/clipboard/formats",
            tok,
            {
                "items": {"files": ["m3_clip_test.txt"]},
                "capture_snapshot": True,
                "snapshot_ttl_ms": 3000,
            },
        )
        ctok = res_b2_req.get("confirm_token")
        if st_b2_req == 403 and res_b2_req.get("error") == "confirm_token_required" and ctok:
            st_b2_ok, res_b2_ok = _req(
                "POST",
                "/clipboard/formats",
                tok,
                {
                    "items": {"files": ["m3_clip_test.txt"]},
                    "capture_snapshot": True,
                    "snapshot_ttl_ms": 3000,
                    "confirm_token": ctok,
                },
            )
            report["stage_b"]["cf_hdrop_file"] = {
                "gate_http": st_b2_req,
                "gate_error": res_b2_req.get("error"),
                "exec_http": st_b2_ok,
                "exec_ok": res_b2_ok.get("ok"),
                "applied_formats": res_b2_ok.get("applied_formats"),
                "status": "PASS" if (st_b2_ok == 200 and res_b2_ok.get("ok")) else "FAIL",
            }
        else:
            report["stage_b"]["cf_hdrop_file"] = {
                "gate_http": st_b2_req,
                "gate_error": res_b2_req.get("error"),
                "status": "FAIL",
            }
    finally:
        if os.path.exists(tmp_file):
            os.remove(tmp_file)

    # 7. 最终恢复原文本并校验哈希一致
    st_fin_w, _ = _req("POST", "/clipboard", tok, {"text": orig_text})
    time.sleep(0.15)
    st_fin_r, cb_fin = _req("GET", "/clipboard", tok)
    fin_sha8 = _sha8(cb_fin.get("text", "")) if st_fin_r == 200 else None
    report["final_restore"] = {
        "write_http": st_fin_w,
        "read_http": st_fin_r,
        "len": len(cb_fin.get("text", "")) if st_fin_r == 200 else None,
        "sha256_8": fin_sha8,
        "matches_orig": (fin_sha8 == orig_sha8),
        "status": "PASS" if (fin_sha8 == orig_sha8) else "FAIL",
    }

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
