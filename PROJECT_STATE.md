# PROJECT_STATE

## 当前基线与阶段

- **基线版本**：`v2.12.0 (P2f — P2 全期完成)`（核对自 `README.md` 与 `CHANGELOG.md`）
- **当前里程碑**：**M5 已完成（9 项改善全部执行完毕，待独立结尾审查）**
- **绑定约束**：`127.0.0.1:8765`（严禁改绑 `0.0.0.0`），`X-Token` 鉴权（`>=32` 字符），`.venv` 虚拟环境（Python 3.12.10），无新增第三方依赖。

## M1 变更清单

1. **[agent.py](agent.py)**
   - **分路由限流优化**：
     - `RATE_LIMIT_EXEMPT_PATHS = {"/health"}`：探活接口豁免限流，永不被业务限流阻塞。
     - `RATE_LIMIT_HEAVY_PATHS = {"/file", "/batch", "/elements"}`：重负载/高风险路由独立滑动窗口桶（`RATE_LIMIT_HEAVY_PER_MIN = 30` / 60s）。
     - 其余常规路由独立桶保持 `RATE_LIMIT_PER_MIN = 120` / 60s。
     - 触发限流统一返回 HTTP `429` 与 `{"ok": false, "error": "rate_limited", "retry_after_ms": <int>}`。
   - **快捷键白名单与分级拦截**（覆盖 `POST /key` 及 `POST /batch` 内 `key` 动作）：
     - 统一校验函数 `_classify_and_validate_keys()`：
       - **高危硬拦截**（`HARD_BLOCKED_COMBOS`）：`win+r`、`win+l`、`win+x`（含 `winleft`/`winright`/`lwin`/`rwin`）、`ctrl+alt+del`/`ctrl+alt+delete`、`ctrl+esc`、`ctrl+shift+esc` 直接拒绝（`/key` 返 `403 blocked_key_combo`，`/batch` 返 `403 batch_dangerous_action_forbidden`），不走确认绕过。
       - **非法/未定义键名**：一律返回 `400 bad_params`，不猜测修正。
       - **受控确认白名单**（`CONTROLLED_CONFIRM_COMBOS`）：`alt+f4` 在 `/key` 强制走两阶段确认（未确认返回 `confirm_required` 附 `confirm_id`，支持 `POST /confirm` 消费 `confirm_id` 或 `POST /key` 携带 `confirm_token` 一次性核销，重放拒绝）；在 `/batch` 内返回 `403 batch_dangerous_action_forbidden`。
       - **常规白名单**：`ALLOWED_KEYS` 与可打印 ASCII 单字符直接放行。
   - **重启自恢复告警**：
     - 新增 `init_runtime_state()` 与 `mark_clean_shutdown()`（`atexit` 注册），维护 `runtime_state.json`（仅含 `boot_id`、`started_at`、`pid`、`clean_shutdown`、`ended_at`，无任何敏感内容）。
     - `GET /health` 新增字段：`boot_id`、`started_at`、`unclean_restart`（布尔）、`ephemeral_state_reset`（布尔），保留 `uptime_s` 及所有既有字段向后兼容。

2. **[test_m1.py](test_m1.py)**（新增）
   - 覆盖分路由限流隔离与 `/health` 豁免、429 `retry_after_ms`、`alt+f4` 两阶段确认与重放拦截、高危组合键硬拦截、非法键名 `bad_params`、异常/正常重启 `unclean_restart` 判定及基线回归校验。

3. **[PROJECT_STATE.md](PROJECT_STATE.md)**（新建）
   - 记录 M1 改动文件、测试结论与当前状态（待进入 M2）。

## M1 验收测试结论

- 执行环境：`D:\software\windows-for-muse\.venv\Scripts\python.exe`（Python 3.12.10）
- 语法编译检查：`python -m py_compile agent.py security_p1a.py test_m1.py` 通过（退出码 0）。
- 单元测试：`python test_m1.py` 11 项用例全部通过（`Ran 11 tests in 0.692s`, `OK`）。
- 截图落盘检查：零截图落盘（测试中 mock `pyautogui.press`/`pyautogui.hotkey`，未触发截屏）。

## M2 变更清单（虚拟列表滚动锚点验证）

- **改前备份**：`backup/m2_pre/`（已备份修改前 `agent.py` 与 `PROJECT_STATE.md`）

1. **[agent.py](agent.py)**
   - **跨滚动引用失效与 `scroll_epoch`**：
     - `UiaSnapshotStore` 新增按窗口维护的 `scroll_epoch`（`get_scroll_epoch(hwnd)` / `invalidate_hwnd(hwnd)` 递增）。
     - `GET /elements` 与每条 `element_ref` 均附带 `scroll_epoch`；`_parse_element_ref()` 兼容可选 `scroll_epoch`；`validate_ref()`、`POST /uia/invoke`、`POST /uia/set_value` 与 `POST /batch` 均校验 `scroll_epoch` 与快照代数，跨滚动复用旧引用一律拒为 `409 stale_element_ref`。
   - **滚动锚点 `verify`**：
     - `POST /scroll` 及 `POST /batch` 内 `scroll` 步支持 `anchor_region`、`anchor_threshold`（默认 `0.005`）与 `max_drift_threshold`（支持置于 `verify` 内或直接置于请求顶层，兼容原有 `threshold`/`min_diff`/`max_anchor_drift`）。
     - 内存比对 `anchor_region` 前后局部帧并检查滚动前后前台窗口一致性：
       - 无变化（触底/未动）→ `422 verify_failed`（`anchor_status: "unchanged"`）
       - 整体突变超 `max_drift_threshold` → `422 anchor_drift`（`anchor_status: "drifted"`）
       - 前台窗口变化 → `409 foreground_lost`（`anchor_status: "foreground_lost"`）
       - 正常步进滚动 → `200 ok: true`、`anchor_status: "ok"`、`diff_ratio`、`scroll_epoch` 递增、`refresh_elements_recommended: true`。
     - 不传 `anchor_region` / `verify` 时保持旧 `scroll` 接口完全向后兼容。

2. **[tests/fixtures/virtual_list.html](tests/fixtures/virtual_list.html)**（新增）
   - 零外链本地虚拟列表夹具（固定高度容器 + 10 节点 DOM 复用池动态替换行内容）。

3. **[test_m2.py](test_m2.py)**（新增）
   - 覆盖滚动后 `scroll_epoch` 递增与 `stale_element_ref` 拒绝、`anchor_region` 越界 `400 bad_params`、`verify_failed`、`anchor_drift`、`foreground_lost`、正常步进滚动及旧 `scroll` 兼容性。

## M2 验收测试结论

- 执行环境：`D:\software\windows-for-muse\.venv\Scripts\python.exe`（Python 3.12.10）
- 语法编译检查：`python -m py_compile agent.py security_p1a.py test_m1.py test_m2.py` 通过（退出码 0）。
- 全量单元测试：`python -m unittest test_m1 test_m2 -v` **18 项用例全部通过**（`Ran 18 tests in 0.695s`, `OK`）。
- 截图落盘检查：零截图落盘。

## M3 真机与条件实测清单（无业务源码修改）

- **实测报告**：[docs/verify-m3-report.md](docs/verify-m3-report.md)
- **验证脚本**：
  - [scripts/verify_m3_clipboard.py](scripts/verify_m3_clipboard.py)
  - [scripts/verify_m3_dpi.py](scripts/verify_m3_dpi.py)
  - [scripts/verify_m3_todesk_step.py](scripts/verify_m3_todesk_step.py)
- **实测结论摘要**：
  - 前置活进程 `/health` 核对：`PASS`（已重启加载 M1+M2 代码，并实测验证 `unclean_restart: true` / `ephemeral_state_reset: true`）。
  - 剪贴板恢复（#5）：前置只读闸门 `PASS`；阶段 A（中文短文本、2400 字长文本、外部改写保护）`PASS`；阶段 B（内存 PNG 与 `CF_HDROP` 两阶段确认）`PASS`；最终无损恢复原纯文本 `PASS`。
  - 双屏 DPI（#6）：双屏真机实测 `SKIPPED (skipped_single_display)`（当前单屏 `2560x1600 @ 1.25x`）；单屏校准与多屏异 DPI 纯数学换算 `PASS`。
  - ToDesk 共存（#1）：停止态基线、运行态三通道（`click`/`type` 正常放行，`invoke` 连续触发同区域单字符变更因 `diff_ratio=0.000229 < 0.005` 报 `422 noop_detected`）、关闭恢复核对均已记录；顺带复核 `M2` 滚动锚点与 `409 stale_element_ref` `PASS`。
  - 截图落盘检查：服务目录（排除 `.venv` 与 `backup`）及 `%TEMP%` 零新增截图文件。

## M4 三款真实应用只读与合规降级实测（无业务源码修改）

- **实测报告**：[docs/verify-m4-apps.md](docs/verify-m4-apps.md)
- **只读探测脚本**：[scripts/probe_m4_app.py](scripts/probe_m4_app.py)
- **实测结论摘要**（全程零写操作、零键鼠注入、零截图落盘）：
  - **微信桌面版 4.x（`Weixin.exe`）**：`GET /elements` `200`（`60.66 ms`，`26` 节点：`button: 25, edit: 1`），并发 `/health` `19.91 ms`，`shot?grid=1` & `crop` 正常可读（标题与内容已脱敏）。
  - **Epic Games 启动器（`EpicGamesLauncher.exe`）**：`POST /uia/probe` `ready`（`40.91 ms`），`GET /elements` `200`（`65.24 ms`，`16` 节点），并发 `/health` `16.95 ms`，`shot?grid=1` & `crop` 高对比度可读。
  - **SolidWorks 2026 SP4.1（`SLDWORKS.exe`）**：`POST /uia/probe` `empty`（`67.83 ms`），`GET /elements` 快速返回 `uia_empty`（`51.61 ms`，`0` 节点），并发 `/health` `37.5 ms` 不阻塞，`shot?grid=1` & `crop` 正常可读；确认应按 `grid+crop` / 工程接口边界合规降级。
  - **截图落盘复查**：服务目录（排除 `.venv` 与 `backup`）及 `%TEMP%` 最近 2 小时零新增截图文件。

## M5 视觉定位兜底路线评估（只评估、不安装）

- **评估报告**：[docs/visual-grounding-eval.md](docs/visual-grounding-eval.md)
- **评估结论**：
  - **推荐**：维持 **方案 A（`UIA + grid + crop + 局部 verify.diff`）** 作为当前主路线（实测常驻 `~67 MB`、并发 `/health` `16.95–37.5 ms`）。
  - **延后**：方案 B1（RapidOCR 轻量文字定位，存在无文字图标盲区）。
  - **否决**：方案 B2（OmniParser 类）与方案 C1（本地量化 UI-TARS-7B），在 8GB 显存 / 16 GiB 内存下与 SolidWorks / Ollama 共存存在高 OOM 风险。
  - 已在报告中定义 P3 重评量化触发条件（连续 50 次真实非停机/非 3D 视口任务失败率 `> 15%` 或平均 `crop` 重试 `> 3` 轮等）。

## 下一步

- 9 项改善（M1–M5）已全部执行完毕，**独立终审结论：附条件通过（可直接封版）**，详见 [docs/final-audit-9items.md](docs/final-audit-9items.md)。
