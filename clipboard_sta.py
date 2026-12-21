"""windows-for-muse 专用 STA 剪贴板保全与多格式模块 (P2b, v2.8.0)。

设计约束：
- 全部剪贴板读写与恢复严格派发至专用 STA 线程（CoInitializeEx COINIT_APARTMENTTHREADED=2）。
- 保留 v2.7.0 文本 read() / write() 完全向后兼容。
- P2b 新增：text / image_png_b64 (双写 CF_DIB + PNG) / files (CF_HDROP) / html (CF_HTML) 多格式内存快照保全；
  大小/像素上限校验（防 PNG 解压缩炸弹 OOM）；GetClipboardSequenceNumber() + SHA-256 双校验防覆盖恢复。
- OpenClipboard 瞬时占用最多重试 3 次（退避 50ms，总 <=200ms）；STA 队列等待超时 2000ms 返 timeout。
- 剪贴板内容仅存内存且超 snapshot_ttl_ms 自动释放，严禁落盘、严禁进日志。
"""
import base64
import binascii
import ctypes
from ctypes import wintypes
import hashlib
import io
import queue
import secrets
import struct
import sys
import threading
import time

from PIL import Image

CF_UNICODETEXT = 13
CF_DIB = 8
CF_DIBV5 = 17
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002

# P2b §2.2 / §2.4 严格上限
OPEN_RETRY_MAX = 3
OPEN_RETRY_DELAY_S = 0.05  # 重试 3 次，总等待 <= 150ms (<= 200ms)
STA_QUEUE_TIMEOUT_S = 2.0
CLIPBOARD_MAX_TEXT_LEN = 100_000
CLIPBOARD_MAX_RESTORE_MS = 30_000
FMT_TEXT_MAX_BYTES = 1_048_576
FMT_HTML_MAX_BYTES = 1_048_576
FMT_PNG_MAX_BYTES = 10_485_760
FMT_PNG_MAX_PIXELS = 16_777_216
SNAPSHOT_TTL_MIN_MS = 1_000
SNAPSHOT_TTL_MAX_MS = 30_000
SNAPSHOT_TTL_DEFAULT_MS = 15_000
SNAPSHOT_MAX_COUNT = 16
SNAPSHOT_MAX_BYTES_PER_FMT = 16 * 1024 * 1024

Image.MAX_IMAGE_PIXELS = FMT_PNG_MAX_PIXELS


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _hash_format_map(fmt_map: dict) -> str:
    h = hashlib.sha256()
    for fmt_id in sorted(fmt_map.keys()):
        raw = fmt_map[fmt_id]
        h.update(f"{int(fmt_id)}:{len(raw)}:".encode("ascii"))
        h.update(hashlib.sha256(raw).digest())
    return h.hexdigest()


if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)

    _user32.OpenClipboard.argtypes = (wintypes.HWND,)
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = ()
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = ()
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.EnumClipboardFormats.argtypes = (wintypes.UINT,)
    _user32.EnumClipboardFormats.restype = wintypes.UINT
    _user32.IsClipboardFormatAvailable.argtypes = (wintypes.UINT,)
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _user32.GetClipboardData.argtypes = (wintypes.UINT,)
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.GetClipboardSequenceNumber.argtypes = ()
    _user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    _user32.RegisterClipboardFormatW.argtypes = (wintypes.LPCWSTR,)
    _user32.RegisterClipboardFormatW.restype = wintypes.UINT

    _kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalSize.argtypes = (wintypes.HGLOBAL,)
    _kernel32.GlobalSize.restype = ctypes.c_size_t
    _kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
    _kernel32.GlobalFree.restype = wintypes.HGLOBAL

    _ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, wintypes.DWORD)
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoUninitialize.argtypes = ()
    _ole32.CoUninitialize.restype = None

    CF_PNG = int(_user32.RegisterClipboardFormatW("PNG"))
    CF_HTML = int(_user32.RegisterClipboardFormatW("HTML Format"))
else:
    CF_PNG = 0
    CF_HTML = 0


def build_cf_html(html_fragment: str) -> bytes:
    """按 Windows HTML Format 规范生成含精确 UTF-8 字节偏移的 CF_HTML 载荷。"""
    frag_bytes = html_fragment.encode("utf-8")
    prefix = b"<!DOCTYPE html><html><body><!--StartFragment-->"
    suffix = b"<!--EndFragment--></body></html>"
    header_tmpl = (
        "Version:0.9\r\n"
        "StartHTML:{start_html:010d}\r\n"
        "EndHTML:{end_html:010d}\r\n"
        "StartFragment:{start_frag:010d}\r\n"
        "EndFragment:{end_frag:010d}\r\n"
    )
    dummy_hdr = header_tmpl.format(start_html=0, end_html=0, start_frag=0, end_frag=0).encode("ascii")
    start_html = len(dummy_hdr)
    start_frag = start_html + len(prefix)
    end_frag = start_frag + len(frag_bytes)
    end_html = end_frag + len(suffix)
    header = header_tmpl.format(
        start_html=start_html,
        end_html=end_html,
        start_frag=start_frag,
        end_frag=end_frag,
    ).encode("ascii")
    return header + prefix + frag_bytes + suffix


def decode_png_and_build_dib(png_b64: str) -> tuple:
    """严格校验 base64 长度、解码字节与 IHDR 像素数（防解压缩炸弹），返回 ((png_bytes, dib_bytes), err)。"""
    if not isinstance(png_b64, str) or not png_b64:
        return None, ("bad_params", "image_png_b64 必须是非空字符串", 400)
    max_b64_len = (FMT_PNG_MAX_BYTES * 4 // 3) + 16
    if len(png_b64) > max_b64_len:
        return None, ("payload_too_large", "image_png_b64 超过 10MB 上限", 413)
    try:
        png_bytes = base64.b64decode(png_b64.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError):
        return None, ("bad_params", "image_png_b64 不是合法 base64", 400)
    if len(png_bytes) > FMT_PNG_MAX_BYTES:
        return None, ("payload_too_large", "PNG 解码字节超过 10MB 上限", 413)
    # 解码像素前直接校验 PNG 魔数与 IHDR 宽高，拦截解压缩炸弹
    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n" or png_bytes[12:16] != b"IHDR":
        return None, ("bad_params", "image_png_b64 不是有效 PNG 文件", 400)
    w, h = struct.unpack(">II", png_bytes[16:24])
    if w <= 0 or h <= 0 or w * h > FMT_PNG_MAX_PIXELS:
        return None, ("image_too_large", f"PNG 像素总数超限（{w}x{h} > {FMT_PNG_MAX_PIXELS}）", 413)
    try:
        with Image.open(io.BytesIO(png_bytes)) as im:
            if im.format != "PNG":
                return None, ("bad_params", "图像格式必须为 PNG", 400)
            if im.width * im.height > FMT_PNG_MAX_PIXELS:
                return None, ("image_too_large", "PNG 像素总数超限", 413)
            # 转为不透明 RGB（透明背景铺白底）输出标准 24-bit BI_RGB DIB，兼容性最广
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = bg
            else:
                rgb = im.convert("RGB")
            bmp_buf = io.BytesIO()
            rgb.save(bmp_buf, format="BMP")
            dib_bytes = bmp_buf.getvalue()[14:]  # 剥离 14B BITMAPFILEHEADER
    except Image.DecompressionBombError:
        return None, ("image_too_large", "PNG 触发解压缩炸弹保护", 413)
    except Exception:
        return None, ("bad_params", "PNG 解码失败", 400)
    return (png_bytes, dib_bytes), None


def build_cf_hdrop(abs_paths: list) -> bytes:
    """按 Win32 DROPFILES（fWide=1）结构打包 CF_HDROP 载荷。"""
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    body = ("\x00".join(abs_paths) + "\x00\x00").encode("utf-16-le")
    return header + body


def _open_clipboard_with_retry() -> bool:
    for attempt in range(OPEN_RETRY_MAX):
        if _user32.OpenClipboard(None):
            return True
        if attempt < OPEN_RETRY_MAX - 1:
            time.sleep(OPEN_RETRY_DELAY_S)
    return False


def _read_raw_format_locked(fmt_id: int):
    hdata = _user32.GetClipboardData(fmt_id)
    if not hdata:
        return None
    sz = int(_kernel32.GlobalSize(hdata) or 0)
    if sz <= 0 or sz > SNAPSHOT_MAX_BYTES_PER_FMT:
        return None
    ptr = _kernel32.GlobalLock(hdata)
    if not ptr:
        return None
    try:
        return ctypes.string_at(ptr, sz)
    finally:
        _kernel32.GlobalUnlock(hdata)


def _write_raw_format_locked(fmt_id: int, raw: bytes) -> tuple:
    hmem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
    if not hmem:
        return False, "GlobalAlloc failed"
    ptr = _kernel32.GlobalLock(hmem)
    if not ptr:
        _kernel32.GlobalFree(hmem)
        return False, "GlobalLock failed"
    try:
        ctypes.memmove(ptr, raw, len(raw))
    finally:
        _kernel32.GlobalUnlock(hmem)
    if not _user32.SetClipboardData(fmt_id, hmem):
        _kernel32.GlobalFree(hmem)
        return False, f"SetClipboardData({fmt_id}) failed"
    return True, None


def _read_clipboard_locked() -> dict:
    """保留 v2.7.0 文本读取逻辑（须在已持有 OpenClipboard 的 STA 线程内调用）。"""
    if _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        hdata = _user32.GetClipboardData(CF_UNICODETEXT)
        if not hdata:
            return {"kind": "empty", "text": "", "sha256": _sha256_text("")}
        ptr = _kernel32.GlobalLock(hdata)
        if not ptr:
            return {"kind": "error", "detail": "GlobalLock failed"}
        try:
            text = ctypes.wstring_at(ptr)
            return {"kind": "text", "text": text, "sha256": _sha256_text(text)}
        finally:
            _kernel32.GlobalUnlock(hdata)
    first_fmt = _user32.EnumClipboardFormats(0)
    if first_fmt == 0:
        return {"kind": "empty", "text": "", "sha256": _sha256_text("")}
    return {"kind": "non_text"}


def _write_clipboard_locked(text: str) -> tuple:
    if not _user32.EmptyClipboard():
        return False, "EmptyClipboard failed"
    data = (text + "\x00").encode("utf-16-le")
    return _write_raw_format_locked(CF_UNICODETEXT, data)


def _capture_multi_snapshot_locked() -> dict:
    """捕获当前剪贴板常见格式内存快照（不落盘）。"""
    first_fmt = _user32.EnumClipboardFormats(0)
    if first_fmt == 0:
        return {"empty": True, "formats": {}}
    candidate_fmts = [CF_UNICODETEXT, CF_DIB, CF_HDROP]
    if CF_PNG:
        candidate_fmts.append(CF_PNG)
    if CF_HTML:
        candidate_fmts.append(CF_HTML)
    saved = {}
    for fid in candidate_fmts:
        if _user32.IsClipboardFormatAvailable(fid):
            raw = _read_raw_format_locked(fid)
            if raw is not None:
                saved[fid] = raw
    if not saved and _user32.IsClipboardFormatAvailable(CF_DIBV5):
        raw = _read_raw_format_locked(CF_DIBV5)
        if raw is not None:
            saved[CF_DIBV5] = raw
    return {"empty": False, "formats": saved, "had_untracked_only": len(saved) == 0}


def _read_fmt_map_for_ids_locked(fmt_ids: list) -> dict:
    out = {}
    for fid in fmt_ids:
        if _user32.IsClipboardFormatAvailable(fid):
            raw = _read_raw_format_locked(fid)
            if raw is not None:
                out[fid] = raw
    return out


class ClipboardManager:
    """专用 STA 剪贴板守护线程管理器（兼容 v2.7.0 文本接口 + P2b 多格式快照）。"""

    def __init__(self):
        self._cmd_q = queue.Queue()
        self._stop = threading.Event()
        self._timer_lock = threading.Lock()
        self._active_timer = None
        self._gen = 0
        self._snap_lock = threading.Lock()
        self._snapshots = {}  # snapshot_id -> dict (纯内存，过期即清零释放)
        self.alive = False
        self.last_restore = None
        self._thread = threading.Thread(target=self._sta_loop, name="clipboard-sta", daemon=True)
        self._ready = threading.Event()
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def _sta_loop(self) -> None:
        if sys.platform == "win32":
            _ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED (STA)
        self.alive = True
        self._ready.set()
        try:
            while not self._stop.is_set():
                try:
                    task = self._cmd_q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if task is None:
                    break
                fn, done_ev, box = task
                try:
                    box["res"] = fn()
                except Exception as e:
                    box["err"] = e
                finally:
                    done_ev.set()
        finally:
            self.alive = False
            if sys.platform == "win32":
                try:
                    _ole32.CoUninitialize()
                except Exception:
                    pass

    def _call_sta(self, fn, timeout_s: float = STA_QUEUE_TIMEOUT_S):
        done = threading.Event()
        box = {}
        self._cmd_q.put((fn, done, box))
        if not done.wait(timeout=timeout_s):
            raise TimeoutError("clipboard STA operation timed out")
        if "err" in box:
            raise box["err"]
        return box["res"]

    def _evict_expired_snapshots_locked(self, now_ms: int) -> None:
        expired = [sid for sid, ent in self._snapshots.items() if now_ms > ent["expires_at_ms"]]
        for sid in expired:
            ent = self._snapshots.pop(sid, None)
            if ent and "backup" in ent:
                ent["backup"].get("formats", {}).clear()
        if len(self._snapshots) >= SNAPSHOT_MAX_COUNT:
            ordered = sorted(self._snapshots.items(), key=lambda kv: kv[1]["expires_at_ms"])
            for sid, _ in ordered[: len(self._snapshots) - SNAPSHOT_MAX_COUNT + 1]:
                ent = self._snapshots.pop(sid, None)
                if ent and "backup" in ent:
                    ent["backup"].get("formats", {}).clear()

    def snapshot_count(self) -> int:
        now_ms = int(time.time() * 1000)
        with self._snap_lock:
            self._evict_expired_snapshots_locked(now_ms)
            return len(self._snapshots)

    def read(self) -> dict:
        if sys.platform != "win32":
            return {"ok": False, "error": "not_supported", "detail": "仅支持 Windows"}

        def _op():
            if not _open_clipboard_with_retry():
                return {"ok": False, "error": "clipboard_busy", "detail": "剪贴板被占用（已重试 3 次）"}
            try:
                cur = _read_clipboard_locked()
            finally:
                _user32.CloseClipboard()
            if cur["kind"] == "non_text":
                return {"ok": False, "error": "not_text", "detail": "剪贴板当前内容不是文本"}
            if cur["kind"] == "error":
                return {"ok": False, "error": "clipboard_error", "detail": cur["detail"]}
            return {
                "ok": True,
                "text": cur["text"],
                "empty": cur["kind"] == "empty",
                "length": len(cur["text"]),
                "sha256": cur["sha256"],
                "last_restore": self.last_restore,
            }

        return self._call_sta(_op)

    def _run_restore(self, gen_id: int, written_sha256: str, backup: dict) -> None:
        with self._timer_lock:
            if gen_id != self._gen:
                return
            self._active_timer = None

        def _op():
            if not _open_clipboard_with_retry():
                self.last_restore = {
                    "status": "clipboard_busy",
                    "error": "clipboard_busy",
                    "at": round(time.time(), 3),
                }
                return
            try:
                cur = _read_clipboard_locked()
                if cur["kind"] not in ("text", "empty") or cur.get("sha256") != written_sha256:
                    self.last_restore = {
                        "status": "clipboard_overwritten",
                        "error": "clipboard_overwritten",
                        "at": round(time.time(), 3),
                        "written_sha256": written_sha256,
                        "found_kind": cur["kind"],
                        "found_sha256": cur.get("sha256"),
                    }
                    return
                if backup["kind"] == "empty":
                    _user32.EmptyClipboard()
                    self.last_restore = {
                        "status": "restored",
                        "error": None,
                        "at": round(time.time(), 3),
                        "restored_kind": "empty",
                    }
                else:
                    ok, werr = _write_clipboard_locked(backup["text"])
                    self.last_restore = {
                        "status": "restored" if ok else "clipboard_error",
                        "error": None if ok else werr,
                        "at": round(time.time(), 3),
                        "restored_kind": "text",
                    }
            finally:
                _user32.CloseClipboard()

        try:
            self._call_sta(_op, timeout_s=3.0)
        except Exception as e:
            self.last_restore = {
                "status": "clipboard_error",
                "error": str(e),
                "at": round(time.time(), 3),
            }

    def write(self, text: str, restore_after_ms: int = 0) -> dict:
        if sys.platform != "win32":
            return {"ok": False, "error": "not_supported", "detail": "仅支持 Windows"}
        written_sha = _sha256_text(text)

        def _op():
            if not _open_clipboard_with_retry():
                return {"ok": False, "error": "clipboard_busy", "detail": "剪贴板被占用（已重试 3 次）"}
            try:
                backup = _read_clipboard_locked()
                if backup["kind"] == "error":
                    return {"ok": False, "error": "clipboard_error", "detail": backup["detail"]}
                if restore_after_ms > 0 and backup["kind"] == "non_text":
                    return {
                        "ok": False,
                        "error": "not_text",
                        "detail": "原剪贴板为非文本内容，为避免丢失用户数据，拒绝执行带自动恢复的写入",
                    }
                ok, werr = _write_clipboard_locked(text)
                if not ok:
                    return {"ok": False, "error": "clipboard_error", "detail": werr}
            finally:
                _user32.CloseClipboard()
            return {"ok": True, "backup": backup}

        res = self._call_sta(_op)
        if not res.get("ok"):
            return res

        backup = res["backup"]
        with self._timer_lock:
            if self._active_timer is not None:
                self._active_timer.cancel()
                self._active_timer = None
            self._gen += 1
            cur_gen = self._gen
            if restore_after_ms > 0:
                self.last_restore = {
                    "status": "pending",
                    "error": None,
                    "scheduled_at": round(time.time(), 3),
                    "restore_after_ms": restore_after_ms,
                }
                t = threading.Timer(
                    restore_after_ms / 1000.0,
                    self._run_restore,
                    args=(cur_gen, written_sha, backup),
                )
                t.daemon = True
                self._active_timer = t
                t.start()
            else:
                self.last_restore = None

        return {
            "ok": True,
            "length": len(text),
            "written_sha256": written_sha,
            "restore_scheduled": restore_after_ms > 0,
            "restore_after_ms": restore_after_ms,
            "previous_kind": backup["kind"],
        }

    # --- P2b 多格式保全与序列号+哈希双校验 ---

    def apply_formats(
        self,
        fmt_payloads: dict,
        applied_names: list,
        capture_snapshot: bool = True,
        snapshot_ttl_ms: int = SNAPSHOT_TTL_DEFAULT_MS,
        pure_text: str = None,
    ) -> tuple:
        """在专用 STA 线程写入多格式载荷并校验 GetClipboardSequenceNumber() 递增。"""
        if sys.platform != "win32":
            return None, ("not_supported", "仅支持 Windows", 501)

        written_hash = _hash_format_map(fmt_payloads)

        def _op():
            if not _open_clipboard_with_retry():
                return {"ok": False, "err": ("clipboard_busy", "剪贴板被占用（已重试 3 次）", 409)}
            try:
                backup = _capture_multi_snapshot_locked() if capture_snapshot else None
                seq_before = int(_user32.GetClipboardSequenceNumber())
                if not _user32.EmptyClipboard():
                    return {"ok": False, "err": ("clipboard_write_failed", "EmptyClipboard 失败", 500)}
                for fid, raw in fmt_payloads.items():
                    ok, werr = _write_raw_format_locked(fid, raw)
                    if not ok:
                        return {"ok": False, "err": ("clipboard_write_failed", werr, 500)}
            finally:
                _user32.CloseClipboard()
            seq_after = int(_user32.GetClipboardSequenceNumber())
            if seq_after == seq_before:
                return {"ok": False, "err": ("clipboard_write_failed", "剪贴板序列号未递增，写入未确认生效", 500)}
            return {"ok": True, "backup": backup, "seq_after": seq_after}

        try:
            res = self._call_sta(_op, timeout_s=STA_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return None, ("timeout", "剪贴板 STA 队列等待超时（>2000ms）", 408)
        if not res.get("ok"):
            return None, res["err"]

        # 写入新内容使此前文本自动恢复定时器失效，防止误恢复
        with self._timer_lock:
            if self._active_timer is not None:
                self._active_timer.cancel()
                self._active_timer = None
            self._gen += 1

        snapshot_id = None
        expires_at_ms = None
        if capture_snapshot:
            now_ms = int(time.time() * 1000)
            expires_at_ms = now_ms + int(snapshot_ttl_ms)
            snapshot_id = f"cb_{secrets.token_urlsafe(12)}"
            with self._snap_lock:
                self._evict_expired_snapshots_locked(now_ms)
                self._snapshots[snapshot_id] = {
                    "snapshot_id": snapshot_id,
                    "backup": res["backup"],
                    "expected_seq": res["seq_after"],
                    "written_hash": written_hash,
                    "written_fmt_ids": sorted(fmt_payloads.keys()),
                    "applied_formats": list(applied_names),
                    "pure_text": pure_text,
                    "expires_at_ms": expires_at_ms,
                }
        return {
            "ok": True,
            "snapshot_id": snapshot_id,
            "applied_formats": list(applied_names),
            "seq_after": res["seq_after"],
            "expires_at_ms": expires_at_ms,
        }, None

    def get_snapshot_info(self, snapshot_id: str) -> tuple:
        now_ms = int(time.time() * 1000)
        with self._snap_lock:
            self._evict_expired_snapshots_locked(now_ms)
            ent = self._snapshots.get(snapshot_id)
            if ent is None:
                return None, ("snapshot_expired", "snapshot_id 不存在或已过期", 410)
            return {
                "snapshot_id": snapshot_id,
                "applied_formats": list(ent["applied_formats"]),
                "pure_text": ent["pure_text"],
                "expires_at_ms": ent["expires_at_ms"],
            }, None

    def write_chunk_for_snapshot(self, snapshot_id: str, chunk_text: str) -> tuple:
        """分块粘贴内部调用：写入文本分块并同步刷新 snapshot 的 expected_seq 与 written_hash。"""
        raw = (chunk_text + "\x00").encode("utf-16-le")
        fmt_map = {CF_UNICODETEXT: raw}
        new_hash = _hash_format_map(fmt_map)

        def _op():
            if not _open_clipboard_with_retry():
                return {"ok": False, "err": ("clipboard_busy", "剪贴板被占用（已重试 3 次）", 409)}
            try:
                seq_before = int(_user32.GetClipboardSequenceNumber())
                if not _user32.EmptyClipboard():
                    return {"ok": False, "err": ("clipboard_write_failed", "EmptyClipboard 失败", 500)}
                ok, werr = _write_raw_format_locked(CF_UNICODETEXT, raw)
                if not ok:
                    return {"ok": False, "err": ("clipboard_write_failed", werr, 500)}
            finally:
                _user32.CloseClipboard()
            seq_after = int(_user32.GetClipboardSequenceNumber())
            if seq_after == seq_before:
                return {"ok": False, "err": ("clipboard_write_failed", "分块写入序列号未递增", 500)}
            return {"ok": True, "seq_after": seq_after}

        try:
            res = self._call_sta(_op, timeout_s=STA_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return False, ("timeout", "剪贴板 STA 队列等待超时（>2000ms）", 408)
        if not res.get("ok"):
            return False, res["err"]

        with self._snap_lock:
            ent = self._snapshots.get(snapshot_id)
            if ent is not None:
                ent["expected_seq"] = res["seq_after"]
                ent["written_hash"] = new_hash
                ent["written_fmt_ids"] = [CF_UNICODETEXT]
        return True, None

    def restore_snapshot(self, snapshot_id: str, strict_restore: bool = False) -> dict:
        """恢复前执行序列号 + 内容哈希双校验，防覆盖用户新剪贴板内容。"""
        now_ms = int(time.time() * 1000)
        with self._snap_lock:
            self._evict_expired_snapshots_locked(now_ms)
            ent = self._snapshots.pop(snapshot_id, None)
        if ent is None:
            return {"restored": False, "restore_status": "snapshot_expired", "conflict": False}

        expected_seq = ent["expected_seq"]
        written_hash = ent["written_hash"]
        written_fmt_ids = ent["written_fmt_ids"]
        backup = ent["backup"]

        def _op():
            if not _open_clipboard_with_retry():
                return {"restored": False, "restore_status": "skipped_busy", "conflict": False}
            try:
                cur_seq = int(_user32.GetClipboardSequenceNumber())
                cur_map = _read_fmt_map_for_ids_locked(written_fmt_ids)
                cur_hash = _hash_format_map(cur_map)
                if cur_seq != expected_seq or cur_hash != written_hash:
                    return {
                        "restored": False,
                        "restore_status": "skipped_user_modified",
                        "conflict": True,
                    }
                if backup.get("empty"):
                    _user32.EmptyClipboard()
                    return {"restored": True, "restore_status": "restored", "conflict": False}
                saved_fmts = backup.get("formats", {})
                if not saved_fmts:
                    return {"restored": False, "restore_status": "skipped_user_modified", "conflict": False}
                if not _user32.EmptyClipboard():
                    return {"restored": False, "restore_status": "skipped_busy", "conflict": False}
                for fid, raw in saved_fmts.items():
                    _write_raw_format_locked(fid, raw)
                return {"restored": True, "restore_status": "restored", "conflict": False}
            finally:
                _user32.CloseClipboard()
                if backup and "formats" in backup:
                    backup["formats"].clear()

        try:
            res = self._call_sta(_op, timeout_s=STA_QUEUE_TIMEOUT_S)
        except TimeoutError:
            if backup and "formats" in backup:
                backup["formats"].clear()
            return {"restored": False, "restore_status": "skipped_timeout", "conflict": False}

        if res.get("conflict"):
            self.last_restore = {
                "status": "clipboard_overwritten",
                "error": "clipboard_overwritten",
                "at": round(time.time(), 3),
            }
        elif res.get("restored"):
            self.last_restore = {
                "status": "restored",
                "error": None,
                "at": round(time.time(), 3),
            }
        return res

    def shutdown(self) -> None:
        with self._timer_lock:
            if self._active_timer is not None:
                self._active_timer.cancel()
                self._active_timer = None
        with self._snap_lock:
            for ent in self._snapshots.values():
                if ent.get("backup") and "formats" in ent["backup"]:
                    ent["backup"]["formats"].clear()
            self._snapshots.clear()
        self._stop.set()
        self._cmd_q.put(None)
        self._thread.join(timeout=1.5)
