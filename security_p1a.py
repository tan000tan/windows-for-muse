"""windows-for-muse P1a 安全模块：绑定式两阶段 confirm + transfer 隔离文件管理。

严格遵循审核记录 P0-1 / P0-2 与 Gemini 第二轮复审要求：
- confirm：服务端保存 canonical 参数，绑定 SHA256(action|canonical_params|hwnd/path|nonce|exp)，
  CAS 原子单次消费，默认/上限 120 秒过期作废，确认时不接受重传任何业务参数。
- file：仅限 <repo_root>\\transfer\\ 单层目录内普通数据文件读写/删除；
  禁可执行/脚本/快捷方式/镜像扩展名（含 .hta/.wsf/.inf/.iso/.img）及 token/源码/启动脚本等配置劫持目标；
  拦截路径穿越、符号链接/junction 重解析点逃逸、保留设备名、ADS；
  并发=1、单文件 ≤20MB、每分钟次数与字节限流；读写删默认均与 confirm 联动；响应禁止 Content-Disposition。
"""
import base64
import binascii
from collections import deque
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time

CONFIRM_DEFAULT_TTL_S = 120
CONFIRM_MAX_PENDING = 50
CONFIRM_MAX_CONSUMED_HISTORY = 500
CONFIRM_CONSUMED_TTL_S = 3600
CONFIRM_MAX_PENDING_PAYLOAD_BYTES = 20 * 1024 * 1024

FILE_MAX_BYTES = 20 * 1024 * 1024
FILE_RATE_OPS_PER_MIN = 20
FILE_RATE_BYTES_PER_MIN = 60 * 1024 * 1024
FILE_MAX_NAME_LEN = 128
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

# 禁写/禁读/禁覆盖扩展名（含框架 + P0-1 + 复审补充 .hta/.wsf/.inf/.iso/.img）
FORBIDDEN_EXTENSIONS = frozenset({
    ".exe", ".dll", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".lnk",
    ".msi", ".reg", ".scr", ".com",
    ".hta", ".wsf", ".inf", ".iso", ".img",
    ".vbe", ".jse", ".wsh", ".msc", ".cpl", ".pif", ".jar",
    ".py", ".pyw", ".pyc", ".pyd", ".ps1xml", ".psm1", ".psd1",
    ".sys", ".drv", ".ocx", ".sh", ".url", ".appx", ".msix",
    ".scf", ".job", ".wasm", ".gadget",
    ".key", ".pem", ".pfx", ".p12", ".crt", ".cer",
})

# 受保护文件名（即使出现在 transfer\ 内也拒绝读写/覆盖/删除）
PROTECTED_FILENAMES = frozenset({
    "token.txt", "agent.py", "uia_worker.py", "security_p1a.py",
    "clipboard_sta.py", "start.ps1", "requirements.txt",
    ".env", ".gitignore", "desktop.ini", "autorun.inf",
    "web.config", "app.config", "settings.json", "thumbs.db",
})

WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> tuple:
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _is_reparse_point(path: str) -> bool:
    if os.path.islink(path):
        return True
    if os.name == "nt":
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetFileAttributesW.argtypes = (wintypes.LPCWSTR,)
        k32.GetFileAttributesW.restype = wintypes.DWORD
        attrs = k32.GetFileAttributesW(path)
        if attrs != 0xFFFFFFFF and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    return False


class ConfirmStore:
    """绑定式两阶段 confirm 存储（内存，服务重启后自动失效）。"""

    def __init__(self, ttl_s: int = CONFIRM_DEFAULT_TTL_S):
        self._ttl_s = min(int(ttl_s), CONFIRM_DEFAULT_TTL_S)
        self._lock = threading.Lock()
        self._pending = {}
        self._consumed = {}  # confirm_id -> consumed_unix_ts

    @staticmethod
    def _compute_binding_hash(action: str, canonical_json: str, target: str, nonce: str, exp: int) -> str:
        raw = f"{action}|{canonical_json}|{target}|{nonce}|{exp}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _evict_expired_locked(self, now: float) -> None:
        expired_ids = [cid for cid, item in self._pending.items() if now > item["exp"]]
        for cid in expired_ids:
            self._pending.pop(cid, None)
        old_consumed = [cid for cid, ts in self._consumed.items() if now - ts > CONFIRM_CONSUMED_TTL_S]
        for cid in old_consumed:
            self._consumed.pop(cid, None)

    def create(
        self,
        action: str,
        canonical_params: dict,
        target: str,
        summary: str,
        executor,
        payload_bytes: int = 0,
    ) -> tuple:
        now = time.time()
        exp = int(now + self._ttl_s)
        nonce = secrets.token_hex(16)
        canonical_json = json.dumps(canonical_params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        binding_hash = self._compute_binding_hash(action, canonical_json, target, nonce, exp)
        cid = secrets.token_urlsafe(24)

        with self._lock:
            self._evict_expired_locked(now)
            if len(self._pending) >= CONFIRM_MAX_PENDING:
                return None, ("confirm_queue_full", "待确认队列已满，请稍后再试", 429)
            cur_payload = sum(item["payload_bytes"] for item in self._pending.values())
            if payload_bytes > 0 and cur_payload + payload_bytes > CONFIRM_MAX_PENDING_PAYLOAD_BYTES:
                return None, ("confirm_queue_full", "待确认文件缓存已达上限（20MB），请先确认或等待过期", 429)
            self._pending[cid] = {
                "action": action,
                "canonical_params": canonical_params,
                "canonical_json": canonical_json,
                "target": target,
                "nonce": nonce,
                "exp": exp,
                "binding_hash": binding_hash,
                "summary": summary,
                "executor": executor,
                "payload_bytes": int(payload_bytes),
            }

        return {
            "ok": False,
            "error": "confirm_required",
            "detail": "命中受控/高危操作，请调用 POST /confirm 且仅传 confirm_id 确认执行",
            "confirm_id": cid,
            "action": action,
            "summary": summary,
            "binding_hash": binding_hash,
            "expires_at": exp,
            "expires_in_s": self._ttl_s,
        }, None

    def consume_and_execute(self, confirm_id: str) -> tuple:
        """CAS 原子单次弹出并校验绑定哈希；重放/过期/篡改一律拒绝。"""
        now = time.time()
        with self._lock:
            self._evict_expired_locked(now)
            if confirm_id in self._consumed:
                return None, ("confirm_replayed", "该 confirm_id 已被使用，禁止重放", 409)
            entry = self._pending.pop(confirm_id, None)
            if entry is None:
                return None, ("confirm_not_found_or_expired", "confirm_id 不存在或已过期", 404)
            # 先标记已消费再释放锁执行，保证并发请求第二次必然命中 confirm_replayed
            if len(self._consumed) >= CONFIRM_MAX_CONSUMED_HISTORY:
                oldest = min(self._consumed.items(), key=lambda kv: kv[1])[0]
                self._consumed.pop(oldest, None)
            self._consumed[confirm_id] = now

        if now > entry["exp"]:
            return None, ("confirm_expired", "confirm_id 已过期作废", 410)

        recomputed = self._compute_binding_hash(
            entry["action"],
            entry["canonical_json"],
            entry["target"],
            entry["nonce"],
            entry["exp"],
        )
        if not hmac.compare_digest(recomputed, entry["binding_hash"]):
            return None, ("confirm_mismatch", "动作绑定哈希校验失败，已作废不执行", 409)

        return entry["executor"](entry["canonical_params"]), None

    def verify_and_consume_token(self, confirm_id: str, expected_action: str, expected_params: dict, expected_target: str) -> tuple:
        """供外部受控路由（如 CF_HDROP）按 action+规范化参数+目标 CAS 单次核销 confirm_token。"""
        if not isinstance(confirm_id, str) or not confirm_id.strip():
            return False, ("confirm_token_invalid", "confirm_token 非法", 403)
        cid = confirm_id.strip()
        expected_json = json.dumps(expected_params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        now = time.time()
        with self._lock:
            self._evict_expired_locked(now)
            if cid in self._consumed:
                return False, ("confirm_token_invalid", "confirm_token 已被使用，禁止重放", 403)
            entry = self._pending.get(cid)
            if entry is None or now > entry["exp"]:
                self._pending.pop(cid, None)
                return False, ("confirm_token_invalid", "confirm_token 不存在或已过期", 403)
            # 先核验绑定参数一致，再原子弹出消费
            recomputed = self._compute_binding_hash(
                entry["action"], entry["canonical_json"], entry["target"], entry["nonce"], entry["exp"]
            )
            if (
                entry["action"] != expected_action
                or entry["canonical_json"] != expected_json
                or entry["target"] != expected_target
                or not hmac.compare_digest(recomputed, entry["binding_hash"])
            ):
                return False, ("confirm_token_invalid", "confirm_token 与当前请求参数不匹配", 403)
            self._pending.pop(cid, None)
            if len(self._consumed) >= CONFIRM_MAX_CONSUMED_HISTORY:
                oldest = min(self._consumed.items(), key=lambda kv: kv[1])[0]
                self._consumed.pop(oldest, None)
            self._consumed[cid] = now
        return True, None

    def pending_count(self) -> int:
        return len(self._pending)


class TransferFileManager:
    """严格隔离于 <repo_root>\\transfer\\ 单层目录的文件传输控制器。"""

    def __init__(self, transfer_dir: str, confirm_store: ConfirmStore):
        self._transfer_dir = os.path.abspath(transfer_dir)
        self._confirms = confirm_store
        self._op_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._op_hits = deque()
        self._byte_hits = deque()  # (monotonic_ts, bytes)
        self._ensure_dir()

    def _ensure_dir(self) -> None:
        os.makedirs(self._transfer_dir, exist_ok=True)
        if _is_reparse_point(self._transfer_dir):
            raise RuntimeError("transfer 目录不得为符号链接或重解析点")

    def is_ready(self) -> bool:
        try:
            return os.path.isdir(self._transfer_dir) and not _is_reparse_point(self._transfer_dir)
        except Exception:
            return False

    def _check_and_record_rate(self, nbytes: int) -> tuple:
        now = time.monotonic()
        with self._rate_lock:
            while self._op_hits and now - self._op_hits[0] > 60:
                self._op_hits.popleft()
            while self._byte_hits and now - self._byte_hits[0][0] > 60:
                self._byte_hits.popleft()
            if len(self._op_hits) >= FILE_RATE_OPS_PER_MIN:
                return False, f"文件操作超过每分钟 {FILE_RATE_OPS_PER_MIN} 次上限"
            used_bytes = sum(b for _, b in self._byte_hits)
            if used_bytes + nbytes > FILE_RATE_BYTES_PER_MIN:
                return False, "文件传输超过每分钟 60MB 上限"
            self._op_hits.append(now)
            self._byte_hits.append((now, int(nbytes)))
        return True, None

    def validate_and_resolve(self, name, distinct_ext_error: bool = False) -> tuple:
        """规范化并校验单层 basename，防穿越/符号链接/重解析点/禁用后缀/受保护目标。"""
        if not isinstance(name, str) or not name:
            return None, ("bad_params", "name 必须是非空字符串", 400)
        if len(name) > FILE_MAX_NAME_LEN:
            return None, ("bad_params", f"name 长度超过 {FILE_MAX_NAME_LEN} 字符", 400)
        if name != name.strip() or name.endswith("."):
            return None, ("path_not_allowed", "文件名禁止前导/尾随空白或尾随点", 403)
        if name.startswith("."):
            return None, ("path_not_allowed", "禁止读写以点开头的隐藏/配置文件", 403)
        if name.startswith("\\\\") or name.startswith("//"):
            return None, ("path_not_allowed", "禁止 UNC 路径", 403)
        if any(ch in name for ch in ("/", "\\", ":", "\x00", "*", "?", "<", ">", "|", '"')):
            return None, ("path_not_allowed", "禁止路径分隔符、盘符、ADS 或通配符", 403)
        if any(ord(ch) < 32 for ch in name):
            return None, ("path_not_allowed", "文件名含控制字符", 403)
        if ".." in name or os.path.basename(name) != name:
            return None, ("path_not_allowed", "禁止路径穿越", 403)

        lower = name.lower()
        stem = lower.split(".", 1)[0]
        if stem.upper() in WINDOWS_RESERVED_NAMES:
            return None, ("path_not_allowed", "禁止 Windows 保留设备名", 403)
        if lower in PROTECTED_FILENAMES or (lower.endswith(".txt") and "token" in lower):
            return None, ("path_not_allowed", "禁止操作受保护的凭据/源码/配置目标", 403)
        _, ext = os.path.splitext(lower)
        if ext in FORBIDDEN_EXTENSIONS:
            err_code = "forbidden_extension" if distinct_ext_error else "path_not_allowed"
            return None, (err_code, f"禁止可执行/脚本/快捷方式/镜像后缀: {ext}", 403)

        if not self.is_ready():
            return None, ("path_not_allowed", "transfer 隔离目录不可用或为重解析点", 403)

        candidate = os.path.join(self._transfer_dir, name)
        if _is_reparse_point(candidate):
            return None, ("path_not_allowed", "禁止符号链接或重解析点逃逸", 403)

        real_base = os.path.realpath(self._transfer_dir)
        real_target = os.path.realpath(candidate)
        try:
            common = os.path.commonpath([real_base, real_target])
        except ValueError:
            return None, ("path_not_allowed", "路径越出 transfer 目录", 403)
        if common != real_base or os.path.dirname(real_target) != real_base:
            return None, ("path_not_allowed", "路径越出 transfer 单层目录", 403)
        if os.path.isdir(real_target):
            return None, ("path_not_allowed", "仅允许普通文件，不允许目录", 403)
        return (name, real_target), None

    def resolve_hdrop_files(self, raw_files) -> tuple:
        """为 CF_HDROP 严格解析 1..20 个位于 transfer 内的合法常规文件，区分 forbidden_extension。"""
        if not isinstance(raw_files, list) or not (1 <= len(raw_files) <= 20):
            return None, ("bad_params", "files 必须是 1-20 项的数组", 400)
        resolved_names = []
        resolved_paths = []
        real_base = os.path.realpath(self._transfer_dir)
        for item in raw_files:
            if not isinstance(item, str) or not item:
                return None, ("bad_params", "files 元素必须是非空字符串", 400)
            # 若调用方传入 transfer 内的绝对规范路径，只允许精确匹配单层 transfer 根目录
            candidate_name = item
            if os.path.isabs(item) and not item.startswith("\\\\") and not item.startswith("//"):
                if ":" in item[2:]:
                    return None, ("path_not_allowed", "禁止 ADS 路径", 403)
                cand_norm = os.path.abspath(item)
                if _is_reparse_point(cand_norm):
                    return None, ("path_not_allowed", "禁止符号链接或重解析点逃逸", 403)
                cand_real = os.path.realpath(cand_norm)
                try:
                    if os.path.commonpath([real_base, cand_real]) != real_base or os.path.dirname(cand_real) != real_base:
                        return None, ("path_not_allowed", "CF_HDROP 路径越出 transfer 单层目录", 403)
                except ValueError:
                    return None, ("path_not_allowed", "CF_HDROP 路径越出 transfer 目录", 403)
                candidate_name = os.path.basename(cand_real)
            res, err = self.validate_and_resolve(candidate_name, distinct_ext_error=True)
            if err:
                return None, err
            cname, rpath = res
            if not os.path.isfile(rpath):
                return None, ("path_not_allowed", "CF_HDROP 目标文件不存在或不是常规文件", 403)
            resolved_names.append(cname)
            resolved_paths.append(rpath)
        dedup_sorted = sorted(set(resolved_names))
        paths_sha = hashlib.sha256("\n".join(dedup_sorted).encode("utf-8")).hexdigest()
        return {"names": resolved_names, "paths": resolved_paths, "paths_sha256": paths_sha, "target": real_base}, None

    def _validate_write_content(self, name: str, raw: bytes) -> tuple:
        if len(raw) > FILE_MAX_BYTES:
            return False, ("file_too_large", f"单文件超过 {FILE_MAX_BYTES // (1024 * 1024)}MB 上限", 413)
        if name.lower().endswith(".xml"):
            head = raw[:4096].lower()
            if b"<task" in head and b"schemas.microsoft.com/windows" in head:
                return False, ("path_not_allowed", "禁止写入计划任务定义 XML", 403)
        return True, None

    def prepare_read(self, name) -> tuple:
        resolved, err = self.validate_and_resolve(name)
        if err:
            return None, err
        clean_name, real_target = resolved
        if not os.path.isfile(real_target):
            return None, ("file_not_found", "transfer 目录中不存在该文件", 404)
        size = os.path.getsize(real_target)
        if size > FILE_MAX_BYTES:
            return None, ("file_too_large", f"单文件超过 {FILE_MAX_BYTES // (1024 * 1024)}MB 上限", 413)
        file_sha, actual_size = _sha256_file(real_target)

        def _exec_read(params):
            if not self._op_lock.acquire(blocking=False):
                return ({"ok": False, "error": "file_busy", "detail": "文件传输并发上限为 1"}, 409)
            try:
                ok_r, r_err = self._check_and_record_rate(params["size"])
                if not ok_r:
                    return ({"ok": False, "error": "file_rate_limited", "detail": r_err}, 429)
                res2, e2 = self.validate_and_resolve(params["name"])
                if e2:
                    return ({"ok": False, "error": e2[0], "detail": e2[1]}, e2[2])
                _, rt2 = res2
                if not os.path.isfile(rt2):
                    return ({"ok": False, "error": "file_not_found", "detail": "文件已不存在"}, 404)
                cur_sha, cur_size = _sha256_file(rt2)
                if cur_size > FILE_MAX_BYTES:
                    return ({"ok": False, "error": "file_too_large", "detail": "文件超过 20MB 上限"}, 413)
                if not hmac.compare_digest(cur_sha, params["sha256"]):
                    return ({"ok": False, "error": "file_changed", "detail": "确认期间文件内容已变化，拒绝读取"}, 409)
                with open(rt2, "rb") as f:
                    data = f.read()
                return ({
                    "ok": True,
                    "name": params["name"],
                    "size": len(data),
                    "sha256": cur_sha,
                    "mime": "application/octet-stream",
                    "content_b64": base64.b64encode(data).decode("ascii"),
                }, 200)
            finally:
                self._op_lock.release()

        return self._confirms.create(
            action="file_read",
            canonical_params={"name": clean_name, "size": actual_size, "sha256": file_sha},
            target=real_target,
            summary=f"读取 transfer/{clean_name} ({actual_size} bytes)",
            executor=_exec_read,
            payload_bytes=0,
        )

    def prepare_write(self, name, content_b64, overwrite: bool) -> tuple:
        resolved, err = self.validate_and_resolve(name)
        if err:
            return None, err
        clean_name, real_target = resolved
        if not isinstance(content_b64, str):
            return None, ("bad_params", "content_b64 必须是字符串", 400)
        if not isinstance(overwrite, bool):
            return None, ("bad_params", "overwrite 必须是布尔值", 400)
        try:
            raw = base64.b64decode(content_b64.encode("ascii"), validate=True)
        except (ValueError, binascii.Error, UnicodeEncodeError):
            return None, ("bad_params", "content_b64 不是合法的 base64", 400)

        ok_c, cerr = self._validate_write_content(clean_name, raw)
        if not ok_c:
            return None, cerr

        exists = os.path.exists(real_target)
        if exists and not overwrite:
            return None, ("file_exists", "目标文件已存在，默认拒绝覆盖（如需覆盖请显式传 overwrite:true 并走 confirm）", 409)

        existing_sha = None
        if exists:
            if not os.path.isfile(real_target):
                return None, ("path_not_allowed", "目标不是普通文件", 403)
            existing_sha, _ = _sha256_file(real_target)

        new_sha = _sha256_bytes(raw)
        action = "file_overwrite" if exists else "file_write"
        captured_bytes = raw

        def _exec_write(params):
            if not self._op_lock.acquire(blocking=False):
                return ({"ok": False, "error": "file_busy", "detail": "文件传输并发上限为 1"}, 409)
            tmp_path = None
            try:
                ok_r, r_err = self._check_and_record_rate(params["size"])
                if not ok_r:
                    return ({"ok": False, "error": "file_rate_limited", "detail": r_err}, 429)
                res2, e2 = self.validate_and_resolve(params["name"])
                if e2:
                    return ({"ok": False, "error": e2[0], "detail": e2[1]}, e2[2])
                _, rt2 = res2
                ex2 = os.path.exists(rt2)
                if params["overwrite"]:
                    if ex2 and params["existing_sha256"] is not None:
                        cur_sha, _ = _sha256_file(rt2)
                        if not hmac.compare_digest(cur_sha, params["existing_sha256"]):
                            return ({"ok": False, "error": "file_changed", "detail": "确认期间原文件已变化，放弃覆盖"}, 409)
                elif ex2:
                    return ({"ok": False, "error": "file_exists", "detail": "确认期间目标文件已创建，拒绝覆盖"}, 409)

                # 原子写入 transfer 目录临时文件再替换
                fd, tmp_path = tempfile.mkstemp(prefix=".wfm_tmp_", suffix=".part", dir=self._transfer_dir)
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(captured_bytes)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_path, rt2)
                    tmp_path = None
                finally:
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                return ({
                    "ok": True,
                    "name": params["name"],
                    "size": params["size"],
                    "sha256": params["sha256"],
                    "overwritten": bool(ex2),
                }, 200)
            finally:
                self._op_lock.release()

        summary = (
            f"覆盖写入 transfer/{clean_name} ({len(raw)} bytes)"
            if exists
            else f"新建写入 transfer/{clean_name} ({len(raw)} bytes)"
        )
        return self._confirms.create(
            action=action,
            canonical_params={
                "name": clean_name,
                "size": len(raw),
                "sha256": new_sha,
                "overwrite": bool(overwrite),
                "existing_sha256": existing_sha,
            },
            target=real_target,
            summary=summary,
            executor=_exec_write,
            payload_bytes=len(raw),
        )

    def prepare_delete(self, name) -> tuple:
        resolved, err = self.validate_and_resolve(name)
        if err:
            return None, err
        clean_name, real_target = resolved
        if not os.path.isfile(real_target):
            return None, ("file_not_found", "transfer 目录中不存在该文件", 404)
        file_sha, actual_size = _sha256_file(real_target)

        def _exec_delete(params):
            if not self._op_lock.acquire(blocking=False):
                return ({"ok": False, "error": "file_busy", "detail": "文件传输并发上限为 1"}, 409)
            try:
                ok_r, r_err = self._check_and_record_rate(0)
                if not ok_r:
                    return ({"ok": False, "error": "file_rate_limited", "detail": r_err}, 429)
                res2, e2 = self.validate_and_resolve(params["name"])
                if e2:
                    return ({"ok": False, "error": e2[0], "detail": e2[1]}, e2[2])
                _, rt2 = res2
                if not os.path.isfile(rt2):
                    return ({"ok": False, "error": "file_not_found", "detail": "文件已不存在"}, 404)
                cur_sha, _ = _sha256_file(rt2)
                if not hmac.compare_digest(cur_sha, params["sha256"]):
                    return ({"ok": False, "error": "file_changed", "detail": "确认期间文件内容已变化，放弃删除"}, 409)
                os.unlink(rt2)
                return ({"ok": True, "name": params["name"], "deleted": True}, 200)
            finally:
                self._op_lock.release()

        return self._confirms.create(
            action="file_delete",
            canonical_params={"name": clean_name, "size": actual_size, "sha256": file_sha},
            target=real_target,
            summary=f"删除 transfer/{clean_name} ({actual_size} bytes)",
            executor=_exec_delete,
            payload_bytes=0,
        )
