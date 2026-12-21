# 致命五档停机报告规范（windows-for-muse P2a）

适用范围（**明确不做自动化，遇即停机交人工接管**）：
1. **游戏反作弊**（`anti_cheat`）
2. **支付**（`payment`）
3. **验证码**（`captcha`）
4. **UAC 提权提示**（`uac`）
5. **锁屏**（`locked`）

## 1. 触发条件

- 窗口/进程命中已知反作弊或 UAC 提权提示；
- 会话处于锁屏态（如截屏/输入接口报锁屏态）；
- 界面出现支付确认、输密码、短信/图形/点击验证码特征；
- 或调用方显式声明进入上述敏感流程。

## 2. 接口与 `/health` 返回规范（停机合同）

- **`GET /health`**（HTTP `200`）：
  - `blocked_state`: `"anti_cheat" | "payment" | "captcha" | "uac" | "locked"`
  - `safe_mode`: `true`
- **执行 / 批量接口**（HTTP `409` 或 `423`）：
  ```json
  {
    "ok": false,
    "error": "policy_halt_<category>",
    "retryable": false,
    "action": "human_takeover"
  }
  ```

## 3. 结构化汇报格式（脱敏）

仅允许输出以下摘要字段，**禁止**附带敏感截图、凭证、支付信息或输入明文：

- `category`（五档之一）
- `hwnd` / `title`（必要时脱敏）
- `timestamp`（ISO 8601）
- `request_id`
- `last_completed_step`

## 4. 禁止重试规则

- 同一任务内**禁止**自动重试、换坐标硬点、切窗口强行覆盖、或降级绕过。
- 禁止调用方/执行器尝试识别、计算、点击、等待或绕过任何验证码或 UAC 提示。
- 必须等待人工接管处理完毕，并由调用方显式下发新的 `request_id` 后才可恢复任务。

*(注：P2a 仅固化本停机规范文档，不实现未经验证的启发式自动检测器，不尝试自动处置五档场景。)*
