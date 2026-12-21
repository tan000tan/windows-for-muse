"""windows-for-muse SoM 编号标注与 shot_id 防过期模块 (P1b)。

设计约束：
- 编号完全基于 UIA 元素列表（复用 /elements 数据），严禁用 OCR 或检测模型伪造编号。
- 框外标注（优先左侧/上方，防遮挡目标中心与避让相邻标注），不留存任何截图到内存缓存或磁盘。
- shot_id 绑定 created_at + expires_at(60s) + hwnd + 每个目标 bbox 区域感知哈希（64-bit dHash + 均色 RGB）。
- click_mark 前重算目标 bbox 区域感知哈希，仅目标区域变化超阈值才判 shot_expired（无关区域变化不误杀）。
"""
import secrets
import threading
import time

from PIL import Image, ImageDraw, ImageFont, ImageStat

SHOT_TTL_S = 60
SHOT_MAX_CACHE = 20
HASH_PAD_PX = 4
HASH_HAMMING_THRESHOLD = 8  # 64-bit dHash 汉明距离上限
AVG_RGB_THRESHOLD = 18.0    # 均色单通道漂移上限（覆盖纯色/填充状态变化）

# 角色配色（高对比边框，标签固定琥珀黄底黑字保证浅色/深色界面都清晰）
_ROLE_COLORS = {
    "checkbox": (22, 163, 74, 235),
    "radiobutton": (22, 163, 74, 235),
    "button": (220, 38, 38, 235),
    "splitbutton": (220, 38, 38, 235),
    "edit": (37, 99, 235, 235),
    "combobox": (37, 99, 235, 235),
    "hyperlink": (147, 51, 234, 235),
    "tabitem": (234, 88, 12, 235),
    "menuitem": (234, 88, 12, 235),
}
_DEFAULT_COLOR = (220, 38, 38, 220)


def padded_bbox_px(rect_px, sw: int, sh: int, pad: int = HASH_PAD_PX):
    x0, y0, x1, y1 = rect_px
    px0 = max(0, min(sw - 1, int(x0) - pad))
    py0 = max(0, min(sh - 1, int(y0) - pad))
    px1 = max(px0 + 1, min(sw, int(x1) + pad))
    py1 = max(py0 + 1, min(sh, int(y1) + pad))
    return [px0, py0, px1, py1]


def compute_region_signature(img: Image.Image, crop_bbox_px=None) -> tuple:
    """在内存计算指定区域 64-bit dHash + 均色 RGB（零额外依赖）。"""
    patch = img.crop(tuple(crop_bbox_px)) if crop_bbox_px is not None else img
    rgb_patch = patch.convert("RGB")
    avg_rgb = tuple(float(v) for v in ImageStat.Stat(rgb_patch).mean[:3])
    gray = rgb_patch.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(gray.getdata())
    dhash = 0
    bit = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            if px[base + col + 1] > px[base + col]:
                dhash |= (1 << bit)
            bit += 1
    return dhash, avg_rgb


def compare_region_signatures(orig_sig: tuple, cur_sig: tuple) -> tuple:
    """返回 (changed: bool, hamming_distance: int, rgb_drift: float)。"""
    orig_hash, orig_rgb = orig_sig
    cur_hash, cur_rgb = cur_sig
    hamming = (int(orig_hash) ^ int(cur_hash)).bit_count()
    rgb_drift = max(abs(orig_rgb[i] - cur_rgb[i]) for i in range(3))
    changed = (hamming > HASH_HAMMING_THRESHOLD) or (rgb_drift > AVG_RGB_THRESHOLD)
    return changed, hamming, rgb_drift


def _boxes_overlap(a, b) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def render_som_image(clean_img: Image.Image, marks: list, max_w: int = 1280, max_long: int = 1600) -> Image.Image:
    """绘制框外编号标注（不遮挡目标中心、尽量避让相邻标签），纯内存返回 RGB 图像。"""
    sw, sh = clean_img.size
    scale = 1.0
    if sw > max_w:
        scale = min(scale, max_w / float(sw))
    longest = max(sw, sh)
    if longest > max_long:
        scale = min(scale, max_long / float(longest))
    if scale < 1.0:
        out_w = max(1, round(sw * scale))
        out_h = max(1, round(sh * scale))
        base = clean_img.resize((out_w, out_h), Image.Resampling.LANCZOS).convert("RGBA")
    else:
        out_w, out_h = sw, sh
        scale = 1.0
        base = clean_img.convert("RGBA")

    overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()
    sx = out_w / float(sw)
    sy = out_h / float(sh)
    placed_labels = []

    for m in marks:
        x0, y0, x1, y1 = m["rect_px"]
        lx0 = max(0, min(out_w - 1, round(x0 * sx)))
        ly0 = max(0, min(out_h - 1, round(y0 * sy)))
        lx1 = max(lx0 + 1, min(out_w - 1, round(x1 * sx)))
        ly1 = max(ly0 + 1, min(out_h - 1, round(y1 * sy)))
        color = _ROLE_COLORS.get(m["role"], _DEFAULT_COLOR)
        draw.rectangle([lx0, ly0, lx1, ly1], outline=color, width=2)

        label = str(m["mark"])
        tb = draw.textbbox((0, 0), label, font=font)
        tw = tb[2] - tb[0]
        th = tb[3] - tb[1]
        pw = tw + 6
        ph = th + 4
        gap = 2

        # 复选框/单选框优先放左侧，其余控件优先放上方外侧
        if m["role"] in ("checkbox", "radiobutton"):
            candidates = [
                (lx0 - pw - gap, ly0 + max(0, (ly1 - ly0 - ph) // 2)),
                (lx0, ly0 - ph - gap),
                (lx1 + gap, ly0 + max(0, (ly1 - ly0 - ph) // 2)),
                (lx0, ly1 + gap),
            ]
        else:
            candidates = [
                (lx0, ly0 - ph - gap),
                (lx0 - pw - gap, ly0),
                (lx0, ly1 + gap),
                (lx1 + gap, ly0),
            ]

        chosen = None
        for cx, cy in candidates:
            if cx < 0 or cy < 0 or cx + pw >= out_w or cy + ph >= out_h:
                continue
            cand_box = (cx, cy, cx + pw, cy + ph)
            if not any(_boxes_overlap(cand_box, pb) for pb in placed_labels):
                chosen = cand_box
                break
        if chosen is None:
            # 边缘兜底钳制，仍尽可能置于框外左/上
            cx = max(0, min(out_w - pw - 1, lx0 - pw - gap if lx0 > pw + gap else lx0))
            cy = max(0, min(out_h - ph - 1, ly0 - ph - gap if ly0 > ph + gap else ly0))
            chosen = (cx, cy, cx + pw, cy + ph)

        placed_labels.append(chosen)
        draw.rectangle(chosen, fill=(255, 204, 0, 238), outline=(20, 20, 20, 230), width=1)
        draw.text((chosen[0] + 3, chosen[1] + 1), label, fill=(10, 10, 10, 255), font=font)

    return Image.alpha_composite(base, overlay).convert("RGB")


class ShotMarkStore:
    """内存态 shot_id 元数据缓存（只存哈希与坐标，不存图片帧；重启后自动失效）。"""

    def __init__(self, ttl_s: int = SHOT_TTL_S, max_cache: int = SHOT_MAX_CACHE):
        self._ttl_s = int(ttl_s)
        self._max_cache = int(max_cache)
        self._lock = threading.Lock()
        self._shots = {}

    def _evict_locked(self, now: float) -> None:
        expired = [sid for sid, ent in self._shots.items() if now > ent["expires_at"]]
        for sid in expired:
            self._shots.pop(sid, None)
        if len(self._shots) >= self._max_cache:
            ordered = sorted(self._shots.items(), key=lambda kv: kv[1]["created_at"])
            for sid, _ in ordered[: len(self._shots) - self._max_cache + 1]:
                self._shots.pop(sid, None)

    def create(self, hwnd: int, screen_px: list, clean_img: Image.Image, elements: list) -> dict:
        sw, sh = screen_px
        now = time.time()
        exp = now + self._ttl_s
        shot_id = f"s_{secrets.token_urlsafe(12)}"

        internal_marks = {}
        public_marks = []
        render_marks = []
        for idx, el in enumerate(elements, start=1):
            hb = padded_bbox_px(el["rect_px"], sw, sh, HASH_PAD_PX)
            dhash, avg_rgb = compute_region_signature(clean_img, hb)
            pub = {
                "mark": idx,
                "role": el["role"],
                "name": el["name"],
                "x": el["x"],
                "y": el["y"],
                "rect_norm": el["rect_norm"],
                "rect_px": el["rect_px"],
                "enabled": el["enabled"],
            }
            if "checked" in el:
                pub["checked"] = el["checked"]
            public_marks.append(pub)
            render_marks.append(pub)
            internal_marks[idx] = {
                **pub,
                "hash_bbox_px": hb,
                "dhash": dhash,
                "avg_rgb": avg_rgb,
            }

        with self._lock:
            self._evict_locked(now)
            self._shots[shot_id] = {
                "shot_id": shot_id,
                "hwnd": int(hwnd),
                "screen_px": [int(sw), int(sh)],
                "created_at": now,
                "expires_at": exp,
                "marks": internal_marks,
            }

        return {
            "shot_id": shot_id,
            "created_at": round(now, 3),
            "expires_at": round(exp, 3),
            "ttl_s": self._ttl_s,
            "marks": public_marks,
            "render_marks": render_marks,
        }

    def lookup(self, shot_id: str, mark_id: int) -> tuple:
        now = time.time()
        with self._lock:
            self._evict_locked(now)
            ent = self._shots.get(shot_id)
            if ent is None:
                return None, None, ("shot_expired", "shot_id 不存在或已过期，请重新调用 GET /shot?marks=1 拍摄", 409)
            if now > ent["expires_at"]:
                self._shots.pop(shot_id, None)
                return None, None, ("shot_expired", "shot_id 已超过时效，请重新调用 GET /shot?marks=1 拍摄", 409)
            mark = ent["marks"].get(mark_id)
            if mark is None:
                return None, None, ("mark_not_found", f"shot_id 中不存在编号 mark={mark_id}", 404)
            return ent, mark, None

    def size(self) -> int:
        return len(self._shots)
