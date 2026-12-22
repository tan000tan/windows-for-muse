"""windows-for-muse M2 单元测试（虚拟列表滚动锚点验证与跨滚动引用失效）。"""

import os
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

os.environ.setdefault("PC_AGENT_TOKEN", "test_token_for_windows_for_muse_m2_unit_tests_32chars")

import agent  # noqa: E402


def _solid_img(w: int, h: int, color: tuple) -> Image.Image:
    return Image.new("RGB", (w, h), color)


def _step_scroll_img(w: int, h: int, stripe_y: int) -> Image.Image:
    """生成部分区域变化（模拟正常步进滚动）的纯内存测试帧。"""
    img = Image.new("RGB", (w, h), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, stripe_y, w, min(h, stripe_y + max(2, h // 5))], fill=(30, 120, 220))
    return img


class BaseM2TestCase(unittest.TestCase):
    def setUp(self):
        self.token = agent.TOKEN
        if len(self.token) < 32:
            agent.TOKEN = "test_token_for_windows_for_muse_m2_unit_tests_32chars"
            self.token = agent.TOKEN
        self.headers = {"X-Token": self.token}
        self.client = agent.app.test_client()
        with agent._rate_lock:
            agent._rate_hits.clear()
        self.store = agent.UiaSnapshotStore(ttl_ms=30000, max_entries=16)


class TestVirtualListScrollEpochAndStaleRef(BaseM2TestCase):
    def test_scroll_invalidates_snapshot_and_bumps_scroll_epoch(self):
        """滚动后同一窗口 scroll_epoch 递增，旧 snapshot_id/element_ref 复用被拒返回 stale_element_ref。"""
        hwnd = 100200
        raw_elements = [
            {"role": "button", "name": "操作 #1", "rect_px": [10, 10, 80, 40], "enabled": True, "_runtime_id_hash": "hash_row_1"},
        ]
        snap_id, _ttl, pub_els = self.store.create(hwnd, raw_elements, max_depth=4)
        ref = pub_els[0]["element_ref"]
        self.assertEqual(ref["hwnd"], hwnd)
        self.assertEqual(ref["snapshot_id"], snap_id)
        self.assertIn("scroll_epoch", ref)
        epoch0 = ref["scroll_epoch"]

        # 滚动前校验通过
        meta, err = self.store.validate_ref(hwnd, snap_id, "hash_row_1", scroll_epoch=epoch0)
        self.assertIsNone(err)
        self.assertIsNotNone(meta)

        # 模拟发生一次滚动（调用 /scroll）
        with patch.object(agent, "UIA_SNAPSHOT_STORE", self.store), \
             patch.object(agent, "_get_screen_size", return_value=(1000, 1000)), \
             patch.object(agent._user32, "GetForegroundWindow", return_value=hwnd), \
             patch.object(agent.pyautogui, "scroll") as mock_scroll:
            resp = self.client.post("/scroll", headers=self.headers, json={"amount": -3})
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["scroll_epoch"], epoch0 + 1)
            mock_scroll.assert_called_once()

        # 滚动后旧 snapshot_id 立即失效
        meta_after, err_after = self.store.validate_ref(hwnd, snap_id, "hash_row_1")
        self.assertIsNone(meta_after)
        self.assertIsNotNone(err_after)
        self.assertEqual(err_after[0], "stale_element_ref")

        # 即便重新获取了新快照，拿旧 epoch 传给 validate_ref 也必须拒为 stale_element_ref
        snap_id2, _ttl2, pub_els2 = self.store.create(hwnd, raw_elements, max_depth=4)
        self.assertEqual(pub_els2[0]["element_ref"]["scroll_epoch"], epoch0 + 1)
        meta_old_ep, err_old_ep = self.store.validate_ref(hwnd, snap_id2, "hash_row_1", scroll_epoch=epoch0)
        self.assertIsNone(meta_old_ep)
        self.assertEqual(err_old_ep[0], "stale_element_ref")

        # 经由 /uia/invoke 复用旧 element_ref 必须返回 409 stale_element_ref
        with patch.object(agent, "UIA_SNAPSHOT_STORE", self.store), \
             patch.object(agent._user32, "IsWindow", return_value=True):
            inv_resp = self.client.post(
                "/uia/invoke",
                headers=self.headers,
                json={"element_ref": ref, "verify": {"mode": "auto"}},
            )
            self.assertEqual(inv_resp.status_code, 409)
            self.assertEqual(inv_resp.get_json()["error"], "stale_element_ref")


class TestScrollAnchorVerify(BaseM2TestCase):
    def test_invalid_anchor_region_returns_bad_params(self):
        """anchor_region 越界或非法格式返回 400 bad_params。"""
        bad_payloads = [
            {"amount": -2, "anchor_region": [-10, 100, 500, 500]},
            {"amount": -2, "anchor_region": [100, 100, 1200, 500]},
            {"amount": -2, "anchor_region": [500, 100, 500, 500]},
            {"amount": -2, "anchor_region": [100, 200, 300]},
            {"amount": -2, "verify": {"anchor_region": [0, 0, 1001, 100]}},
        ]
        for payload in bad_payloads:
            resp = self.client.post("/scroll", headers=self.headers, json=payload)
            self.assertEqual(resp.status_code, 400, f"{payload} 应返回 400")
            self.assertEqual(resp.get_json()["error"], "bad_params")

    def test_unchanged_anchor_region_returns_verify_failed(self):
        """滚动前后局部帧完全一致（触底/未滚成功）判 verify_failed 且 anchor_status=unchanged。"""
        before_img = _solid_img(200, 200, (240, 240, 240))
        after_img = _solid_img(200, 200, (240, 240, 240))
        with patch.object(agent, "UIA_SNAPSHOT_STORE", self.store), \
             patch.object(agent, "_get_screen_size", return_value=(1000, 1000)), \
             patch.object(agent._user32, "GetForegroundWindow", return_value=12345), \
             patch.object(agent.pyautogui, "scroll"), \
             patch.object(agent.time, "sleep"), \
             patch.object(agent.ImageGrab, "grab", side_effect=[before_img, after_img]):
            resp = self.client.post(
                "/scroll",
                headers=self.headers,
                json={
                    "amount": -3,
                    "anchor_region": [100, 100, 300, 300],
                    "anchor_threshold": 0.005,
                },
            )
            self.assertEqual(resp.status_code, 422)
            data = resp.get_json()
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"], "verify_failed")
            self.assertEqual(data["anchor_status"], "unchanged")
            self.assertEqual(data["diff_ratio"], 0.0)

    def test_excessive_drift_returns_anchor_drift(self):
        """滚动前后局部帧突变超 max_drift_threshold 判 anchor_drift 且 anchor_status=drifted。"""
        before_img = _solid_img(200, 200, (255, 255, 255))
        after_img = _solid_img(200, 200, (10, 10, 10))
        with patch.object(agent, "UIA_SNAPSHOT_STORE", self.store), \
             patch.object(agent, "_get_screen_size", return_value=(1000, 1000)), \
             patch.object(agent._user32, "GetForegroundWindow", return_value=12345), \
             patch.object(agent.pyautogui, "scroll"), \
             patch.object(agent.time, "sleep"), \
             patch.object(agent.ImageGrab, "grab", side_effect=[before_img, after_img]):
            resp = self.client.post(
                "/scroll",
                headers=self.headers,
                json={
                    "amount": -3,
                    "anchor_region": [100, 100, 300, 300],
                    "anchor_threshold": 0.005,
                    "max_drift_threshold": 0.5,
                },
            )
            self.assertEqual(resp.status_code, 422)
            data = resp.get_json()
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"], "anchor_drift")
            self.assertEqual(data["anchor_status"], "drifted")
            self.assertGreater(data["diff_ratio"], 0.5)

    def test_foreground_changed_during_scroll_returns_foreground_lost(self):
        """滚动期间前台窗口变化返回 409 foreground_lost。"""
        before_img = _solid_img(200, 200, (240, 240, 240))
        with patch.object(agent, "UIA_SNAPSHOT_STORE", self.store), \
             patch.object(agent, "_get_screen_size", return_value=(1000, 1000)), \
             patch.object(agent._user32, "GetForegroundWindow", side_effect=[12345, 12345, 99999]), \
             patch.object(agent.pyautogui, "scroll"), \
             patch.object(agent.time, "sleep"), \
             patch.object(agent.ImageGrab, "grab", return_value=before_img):
            resp = self.client.post(
                "/scroll",
                headers=self.headers,
                json={"amount": -3, "anchor_region": [100, 100, 300, 300]},
            )
            self.assertEqual(resp.status_code, 409)
            data = resp.get_json()
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"], "foreground_lost")
            self.assertEqual(data["anchor_status"], "foreground_lost")

    def test_normal_step_scroll_succeeds_and_recommends_refresh(self):
        """正常步进滚动返回 ok=true、anchor_status=ok、scroll_epoch 递增与重查提示。"""
        before_img = _step_scroll_img(200, 200, 20)
        after_img = _step_scroll_img(200, 200, 80)
        with patch.object(agent, "UIA_SNAPSHOT_STORE", self.store), \
             patch.object(agent, "_get_screen_size", return_value=(1000, 1000)), \
             patch.object(agent._user32, "GetForegroundWindow", return_value=55555), \
             patch.object(agent.pyautogui, "scroll"), \
             patch.object(agent.time, "sleep"), \
             patch.object(agent.ImageGrab, "grab", side_effect=[before_img, after_img]):
            resp = self.client.post(
                "/scroll",
                headers=self.headers,
                json={
                    "amount": -3,
                    "anchor_region": [100, 100, 300, 300],
                    "anchor_threshold": 0.005,
                    "max_drift_threshold": 0.8,
                },
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["anchor_status"], "ok")
            self.assertGreater(data["diff_ratio"], 0.005)
            self.assertEqual(data["scroll_epoch"], 1)
            self.assertTrue(data["refresh_elements_recommended"])

    def test_legacy_scroll_without_anchor_region_remains_compatible(self):
        """不传 anchor_region 时旧 scroll 调用行为完全兼容。"""
        with patch.object(agent, "UIA_SNAPSHOT_STORE", self.store), \
             patch.object(agent, "_get_screen_size", return_value=(1000, 1000)), \
             patch.object(agent._user32, "GetForegroundWindow", return_value=77777), \
             patch.object(agent.pyautogui, "scroll") as mock_scroll:
            resp = self.client.post("/scroll", headers=self.headers, json={"amount": -2})
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            mock_scroll.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
