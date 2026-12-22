"""windows-for-muse M1 单元与边界测试（限流分层、快捷键白名单分级、重启自恢复告警）。"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

# 在导入 agent 前注入合法长度测试 TOKEN，避免受外部环境变量影响
os.environ.setdefault("PC_AGENT_TOKEN", "test_token_for_windows_for_muse_m1_unit_tests_32chars")

import agent  # noqa: E402


class BaseAgentTestCase(unittest.TestCase):
    def setUp(self):
        self.token = agent.TOKEN
        if len(self.token) < 32:
            agent.TOKEN = "test_token_for_windows_for_muse_m1_unit_tests_32chars"
            self.token = agent.TOKEN
        self.headers = {"X-Token": self.token}
        self.client = agent.app.test_client()
        # 清理限流桶，保证用例隔离
        with agent._rate_lock:
            agent._rate_hits.clear()


class TestRouteRateLimit(BaseAgentTestCase):
    def test_standard_route_rate_limit_and_health_exempt(self):
        """常规路由打满 120/min 触发 429 + retry_after_ms，同时 /health 仍正常返回 200。"""
        with patch.object(agent, "_enumerate_windows", return_value=[]):
            for i in range(120):
                resp = self.client.get("/windows", headers=self.headers)
                self.assertEqual(resp.status_code, 200, f"第 {i+1} 次请求不应被限流")

            blocked = self.client.get("/windows", headers=self.headers)
            self.assertEqual(blocked.status_code, 429)
            data = blocked.get_json()
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"], "rate_limited")
            self.assertIsInstance(data.get("retry_after_ms"), int)
            self.assertGreater(data["retry_after_ms"], 0)

        # /health 必须豁免，不被业务限流阻塞
        health_resp = self.client.get("/health", headers=self.headers)
        self.assertEqual(health_resp.status_code, 200)
        self.assertTrue(health_resp.get_json()["ok"])

    def test_heavy_route_rate_limit_isolated_and_health_exempt(self):
        """高风险/重负载路由（/file, /batch, /elements）打满触发 429，不阻塞常规路由与 /health。"""
        # 用 /batch 触发重负载路由限流（发送空 steps 的轻量非法请求仍计入路由限流）
        heavy_limit = getattr(agent, "RATE_LIMIT_HEAVY_PER_MIN", 30)
        for i in range(heavy_limit):
            resp = self.client.post("/batch", headers=self.headers, json={})
            self.assertNotEqual(resp.status_code, 429, f"heavy 第 {i+1} 次不应被限流")

        blocked = self.client.post("/batch", headers=self.headers, json={})
        self.assertEqual(blocked.status_code, 429)
        data = blocked.get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "rate_limited")
        self.assertIsInstance(data.get("retry_after_ms"), int)
        self.assertGreater(data["retry_after_ms"], 0)

        # /elements 和 /file 同属 heavy 桶，也应受限
        blocked_elem = self.client.get("/elements", headers=self.headers)
        self.assertEqual(blocked_elem.status_code, 429)
        blocked_file = self.client.get("/file?name=a.txt", headers=self.headers)
        self.assertEqual(blocked_file.status_code, 429)

        # 常规路由与 /health 仍正常
        with patch.object(agent, "_enumerate_windows", return_value=[]):
            win_resp = self.client.get("/windows", headers=self.headers)
            self.assertEqual(win_resp.status_code, 200)

        health_resp = self.client.get("/health", headers=self.headers)
        self.assertEqual(health_resp.status_code, 200)
        self.assertTrue(health_resp.get_json()["ok"])


class TestKeyWhitelistAndTiers(BaseAgentTestCase):
    def test_regular_whitelist_key_allowed(self):
        """常规白名单键及组合直接放行执行。"""
        with patch.object(agent.pyautogui, "hotkey") as mock_hotkey, \
             patch.object(agent.pyautogui, "press") as mock_press:
            r1 = self.client.post("/key", headers=self.headers, json={"keys": ["ctrl", "c"]})
            self.assertEqual(r1.status_code, 200)
            self.assertTrue(r1.get_json()["ok"])
            mock_hotkey.assert_called_once_with("ctrl", "c")

            r2 = self.client.post("/key", headers=self.headers, json={"key": "enter"})
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(r2.get_json()["ok"])
            mock_press.assert_called_once_with("enter")

    def test_alt_f4_two_phase_confirm_and_replay_rejected(self):
        """alt+f4 未确认返回 confirm_required，持有效一次性确认凭据放行，重放拒绝。"""
        with patch.object(agent.pyautogui, "hotkey") as mock_hotkey:
            # 1. 未确认调用 /key -> confirm_required
            r1 = self.client.post("/key", headers=self.headers, json={"keys": ["ALT", "F4"]})
            d1 = r1.get_json()
            self.assertFalse(d1["ok"])
            self.assertEqual(d1["error"], "confirm_required")
            cid = d1.get("confirm_id")
            self.assertTrue(isinstance(cid, str) and len(cid) > 0)
            mock_hotkey.assert_not_called()

            # 2. 通过 POST /confirm 消费 confirm_id -> 放行执行
            r2 = self.client.post("/confirm", headers=self.headers, json={"confirm_id": cid})
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(r2.get_json()["ok"])
            mock_hotkey.assert_called_once_with("alt", "f4")

            # 3. 重放同一个 confirm_id -> 拒绝 409 confirm_replayed
            r3 = self.client.post("/confirm", headers=self.headers, json={"confirm_id": cid})
            self.assertEqual(r3.status_code, 409)
            self.assertEqual(r3.get_json()["error"], "confirm_replayed")
            self.assertEqual(mock_hotkey.call_count, 1)

    def test_alt_f4_confirm_token_on_key_endpoint_and_replay_rejected(self):
        """alt+f4 也支持在 POST /key 携带 confirm_token 一次性核销放行，重放拒绝。"""
        with patch.object(agent.pyautogui, "hotkey") as mock_hotkey:
            r1 = self.client.post("/key", headers=self.headers, json={"keys": ["alt", "f4"]})
            cid = r1.get_json()["confirm_id"]

            r2 = self.client.post(
                "/key",
                headers=self.headers,
                json={"keys": ["alt", "f4"], "confirm_token": cid},
            )
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(r2.get_json()["ok"])
            mock_hotkey.assert_called_once_with("alt", "f4")

            # 重放 confirm_token -> 拒绝 403
            r3 = self.client.post(
                "/key",
                headers=self.headers,
                json={"keys": ["alt", "f4"], "confirm_token": cid},
            )
            self.assertEqual(r3.status_code, 403)
            self.assertEqual(r3.get_json()["error"], "confirm_token_invalid")
            self.assertEqual(mock_hotkey.call_count, 1)

    def test_hard_blocked_combos_rejected(self):
        """win+r, win+l, win+x, ctrl+alt+del 等高危组合键一律直接拒绝，不走确认绕过。"""
        dangerous_combos = [
            ["win", "r"],
            ["Win", "L"],
            ["win", "x"],
            ["winleft", "r"],
            ["ctrl", "alt", "del"],
            ["ctrl", "alt", "delete"],
            ["ctrl", "esc"],
            ["ctrl", "shift", "esc"],
        ]
        with patch.object(agent.pyautogui, "hotkey") as mock_hotkey:
            for combo in dangerous_combos:
                resp = self.client.post("/key", headers=self.headers, json={"keys": combo})
                self.assertEqual(resp.status_code, 403, f"{combo} 应直接被 403 拒绝")
                data = resp.get_json()
                self.assertFalse(data["ok"])
                self.assertEqual(data["error"], "blocked_key_combo")
                self.assertNotIn("confirm_id", data)

                # 在 /batch 中也必须整批拒绝
                b_resp = self.client.post(
                    "/batch",
                    headers=self.headers,
                    json={
                        "request_id": f"req-block-{'-'.join(combo)}",
                        "steps": [{"action": "key", "keys": combo}],
                    },
                )
                self.assertEqual(b_resp.status_code, 403, f"/batch 内 {combo} 应被拒绝")
                self.assertEqual(b_resp.get_json()["error"], "batch_dangerous_action_forbidden")
            mock_hotkey.assert_not_called()

    def test_batch_alt_f4_blocked(self):
        """/batch 内不允许 alt+f4 绕过两阶段确认。"""
        b_resp = self.client.post(
            "/batch",
            headers=self.headers,
            json={
                "request_id": "req-batch-alt-f4",
                "steps": [{"action": "key", "keys": ["alt", "f4"]}],
            },
        )
        self.assertEqual(b_resp.status_code, 403)
        self.assertEqual(b_resp.get_json()["error"], "batch_dangerous_action_forbidden")

    def test_invalid_keys_return_bad_params(self):
        """非法或未定义键名在 /key 与 /batch 中一律返回 bad_params，不猜测修正。"""
        invalid_inputs = [
            {"keys": ["nonexistent_key"]},
            {"keys": ["prtsc"]},
            {"keys": [""]},
            {"keys": ["ctrl", "unknown_x"]},
            {"keys": []},
        ]
        for payload in invalid_inputs:
            resp = self.client.post("/key", headers=self.headers, json=payload)
            self.assertEqual(resp.status_code, 400, f"{payload} 应返回 400")
            self.assertEqual(resp.get_json()["error"], "bad_params")

            b_resp = self.client.post(
                "/batch",
                headers=self.headers,
                json={
                    "request_id": f"req-invalid-{id(payload)}",
                    "steps": [{"action": "key", **payload}],
                },
            )
            self.assertEqual(b_resp.status_code, 400)
            self.assertEqual(b_resp.get_json()["error"], "bad_params")


class TestRestartRecovery(BaseAgentTestCase):
    def test_unclean_and_clean_restart_detection(self):
        """模拟残留运行标记启动时 /health 返回 unclean_restart=True；正常关闭后重启返回 False。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "runtime_state.json")

            # 1. 模拟上次异常退出（clean_shutdown=False 残留）
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "boot_id": "old-crash-boot",
                        "started_at": "2026-12-22T00:00:00Z",
                        "pid": 99999,
                        "clean_shutdown": False,
                        "ended_at": None,
                    },
                    f,
                )

            st_unclean = agent.init_runtime_state(state_path=state_file)
            self.assertTrue(st_unclean["unclean_restart"])
            self.assertTrue(st_unclean["ephemeral_state_reset"])
            self.assertNotEqual(st_unclean["boot_id"], "old-crash-boot")

            with patch.object(agent, "_RUNTIME_STATE", st_unclean):
                h1 = self.client.get("/health", headers=self.headers)
                self.assertEqual(h1.status_code, 200)
                hd1 = h1.get_json()
                self.assertEqual(hd1["boot_id"], st_unclean["boot_id"])
                self.assertEqual(hd1["started_at"], st_unclean["started_at"])
                self.assertIn("uptime_s", hd1)
                self.assertIs(hd1["unclean_restart"], True)
                self.assertIs(hd1["ephemeral_state_reset"], True)

            # 确认 runtime_state.json 不含敏感字段
            with open(state_file, "r", encoding="utf-8") as f:
                persisted = json.load(f)
            self.assertEqual(
                set(persisted.keys()),
                {"boot_id", "started_at", "pid", "clean_shutdown", "ended_at"},
            )
            self.assertFalse(persisted["clean_shutdown"])

            # 2. 模拟正常关闭后再启动
            agent.mark_clean_shutdown(state_path=state_file, boot_id=st_unclean["boot_id"])
            st_clean = agent.init_runtime_state(state_path=state_file)
            self.assertFalse(st_clean["unclean_restart"])
            self.assertTrue(st_clean["ephemeral_state_reset"])
            self.assertNotEqual(st_clean["boot_id"], st_unclean["boot_id"])

            with patch.object(agent, "_RUNTIME_STATE", st_clean):
                h2 = self.client.get("/health", headers=self.headers)
                self.assertEqual(h2.status_code, 200)
                hd2 = h2.get_json()
                self.assertIs(hd2["unclean_restart"], False)
                self.assertIs(hd2["ephemeral_state_reset"], True)


class TestRegressionBaseline(BaseAgentTestCase):
    def test_startup_config_still_enforces_loopback_and_token(self):
        with patch.dict(os.environ, {"PC_AGENT_HOST": "0.0.0.0"}):
            with self.assertRaises(SystemExit):
                agent.validate_startup_config()

    def test_health_preserves_legacy_fields(self):
        resp = self.client.get("/health", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        for key in ("ok", "version", "phase", "host", "port", "uptime_s", "p1a", "p1b", "p2b", "p2c", "p2d", "p2e", "p2f"):
            self.assertIn(key, data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
