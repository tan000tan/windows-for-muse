# Changelog

## v2.13.0 (M1–M5 稳定性、安全与实测加固)

- 扩展 `agent.py`（M1–M2）：
  - **分路由限流隔离（#3）**：`RATE_LIMIT_EXEMPT_PATHS = {"/health"}` 豁免探活；`RATE_LIMIT_HEAVY_PATHS = {"/file", "/batch", "/elements"}` 独立桶 `30 次/分`；常规路由 `120 次/分`；超限统一返回 `429 rate_limited` 附 `retry_after_ms`。
  - **快捷键三档分级拦截（#4）**：`_classify_and_validate_keys()` 覆盖 `POST /key` 与 `POST /batch` 内 `key` 动作；高危组合键（`win+r`/`win+l`/`win+x`/`ctrl+alt+del`/`ctrl+esc`/`ctrl+shift+esc`）硬拦截（`403 blocked_key_combo` / `403 batch_dangerous_action_forbidden`）；`alt+f4` 在 `/key` 强制两阶段 `confirm_required` 确认（`/batch` 禁用）；非法键名一律 `400 bad_params`。
  - **重启自恢复告警（#8）**：`init_runtime_state()` 与 `mark_clean_shutdown()`（`atexit`）维护 `runtime_state.json`（仅含 `boot_id`/`started_at`/`pid`/`clean_shutdown`/`ended_at`，零敏感内容）；`GET /health` 增量返回 `boot_id`、`started_at`、`unclean_restart`、`ephemeral_state_reset`。
  - **虚拟列表滚动锚点与引用失效（#9）**：`UiaSnapshotStore` 按窗口维护 `scroll_epoch`，`GET /elements` 与 `element_ref` 附带 `scroll_epoch`，跨滚动复用旧引用拒为 `409 stale_element_ref`；`POST /scroll` 与 `/batch` 滚动步支持 `anchor_region`、`anchor_threshold`、`max_drift_threshold` 局部帧校验（`422 verify_failed` / `422 anchor_drift` / `409 foreground_lost`）。
- 新增测试、夹具、验证脚本与评估报告（M1–M5）：
  - 新增 `test_m1.py`（11 项）、`test_m2.py`（7 项）及零外链夹具 `tests/fixtures/virtual_list.html`。
  - 新增验证脚本 `scripts/verify_m3_clipboard.py`、`scripts/verify_m3_dpi.py`、`scripts/verify_m3_todesk_step.py`、`scripts/probe_m4_app.py`。
  - 新增 `PROJECT_STATE.md`、`docs/verify-m3-report.md`、`docs/verify-m4-apps.md`、`docs/visual-grounding-eval.md`、`docs/final-audit-9items.md`（独立终审结论：附条件通过）。
- **验证层级与客观边界**：
  - **单元测试（18/18 PASS）**：`py_compile` 通过；`unittest test_m1 test_m2 -v` 18 项全绿（覆盖 #3 限流、#4 快捷键 mock 按键、#8 重启状态、#9 滚动锚点与 `409 stale_element_ref`）。
  - **活进程真机已测项**：`#5` 剪贴板恢复 `PASS`（阶段 A 短/长文本与外部改写保护、阶段 B 内存 PNG 与 `CF_HDROP` 两阶段确认及最终无损恢复）；`#2` 微信桌面版 4.x / Epic Games 启动器 / SolidWorks 2026 SP4.1 登录态纯只读实测 `PASS`（零写操作、零键鼠注入、零截图落盘）；`#8` M3 进程中断重拉线上 `/health` 触发 `unclean_restart: true` `PASS`；`#9` Edge `virtual_list.html` 顺带核对 `PASS`。
  - **部分通过 / 条件跳过项**：`#1` ToDesk 共存实测为 **`PARTIAL`**（已测 `ToDesk_Service` 启停与本机运行态 `click`/`type` 放行，未区分“仅服务运行”与“远控连接中”，`409 clipboard_busy` 未单独复现，`invoke` 单字符变动报 `422 noop_detected`）；`#6` 双屏 DPI 真机实测 **`SKIPPED (skipped_single_display)`**（当前单屏 `2560x1600 @ 1.25x`，单屏校准 `0.0 px` 与多屏异 DPI 纯数学换算 `<= 0.003 px` `PASS`）。
  - **离线评估（#7 PASS）**：维持方案 A（`UIA + grid + crop + 局部 verify.diff`，常驻 `~67 MB`），暂缓 RapidOCR，否决本地 UI-TARS-7B/OmniParser。
  - **4 项已知边界**：(1) `POST /clipboard` 定时恢复放弃覆盖时未写 `clipboard_overwritten` 日志（`POST /paste` 已有显式 `409`）；(2) ToDesk 运行态伴随 `409 clipboard_busy` 且“远控连接中”未测；(3) `region_diff` 默认 `0.005` 阈值对紧凑单字符变化（`0.000229`）判 `422 noop_detected`；(4) 微信 `probe` 需显式传 `hwnd`，窗口中心 `crop` 可能落于聊天空白区。

## v2.12.0 (P2f — P2 全期完成)

- 新增只读版本化配置 `config/app_profiles.json`（覆盖 `wechat`/`epic`/`solidworks`/`office`/`browser`/`netcourse`/`qq`/`douyin` 8 类应用推荐降级链与强制红线，无远程写接口）。
- 扩展 `agent.py`：新增纯只读 `GET /diag/route`（校验回环绑定、`transfer` 规范目录、可执行后缀黑名单、`ToDesk_Service` 只读状态、`tailscale serve status` 与 TUN 适配器只读探测，全部参数数组 `shell=False`、`<=1500ms` 超时强杀置 `unknown` 仍返 `200`、0 次重试、脱敏无泄露；`app_profiles.json` 缺失/损坏置 `version="invalid"` 并在 `hints` 告警）；`GET /health` 增量追加 `p2f` 摘要。
- 新增 `fixtures/p2f_cad_canvas_fixture.html` 与 `fixtures/p2f_chat_fixture.html`（零外链，分别用于 SolidWorks/QQ 替代验收）。

## v2.11.0 (P2e)

- 扩展 `agent.py`：
  - 新增单一严格坐标映射 `_norm_to_pixel_strict()`（复用 P2a DPI 公式，越界直拒 `400 bad_params` 绝不钳制）。
  - 强化 `_release_held_inputs(extra_buttons, extra_vks)` 统一键鼠释放兜底并登记 `atexit` 与 `/batch` 装饰器 `_with_input_release_guard`，释放后以 `GetAsyncKeyState` 复核高位归零（未释补发一次）。
  - 新增 `POST /drag`（`CabinetWClass`/`Progman`/`WorkerW` 强绑单次 `confirm_token`；系统敏感路径/标题直拒 `403 restricted_target`；总耗时上限 `steps*50+hold_ms+2000ms` 超时强释返 `408 timeout`；`try/finally` 释放复核；`drag` 纳入 `BATCH_DANGEROUS_ACTIONS` 禁入 `/batch`；0 次重试）。
  - 新增 `POST /context_menu`（彻底无菜单偏移耦合参数；`win32_menu` + `local_diff` 双通道兜底，支持 Win11 XAML 右键菜单；未检出返 `422 menu_not_detected`；0 次重试）。
  - 新增 `POST /hover`（纯 `SetCursorPos` 移动驻留，源码零点击/按键事件；可选 `verify_region`/`threshold` 未达标返 `422 verify_failed`；0 次重试）。
  - `GET /health` 增量追加 `p2e` 摘要。
- 新增 `fixtures/p2e_fixture.html`（零外链：滑块/拖拽槽、Tooltip、HTML5 `<video>` 进度条悬停、右键菜单与 `preventDefault` 拦截区）。

## v2.10.0 (P2d)

- 扩展 `agent.py`：
  - 新增内部复用局部锚点内存像素 diff 模块（`anchor_region`、`diff_region`、`threshold`/`min_diff`、`max_anchor_drift`），纯内存计算并即时释放，不设独立 `/scroll_verify` 接口。
  - 新增 `_detect_modal_popup()`（`IsWindowEnabled`/`GetLastActivePopup`/`GW_OWNER`/`#32770` 同 PID 判定）与 `_release_held_inputs()` 统一键鼠释放兜底钩子（仅抬起实际按下态按键/鼠标键）。
  - 扩展 `POST /scroll`（100% 向后兼容旧用法与 P0b `verify`）：支持 P2d 局部锚点 `verify`（失败返 `422 anchor_drift` / `422 verify_failed`），并在滚动后调用 `UIA_SNAPSHOT_STORE.invalidate_hwnd()` 强制失活旧 `element_ref`。
  - 收口 `POST /batch`：上限提至 `20` 步、`step_timeout_ms` `500..5000`；`request_id` 载荷 SHA-256 幂等重放（`idempotent_replay:true`）与冲突隔离（`409 request_id_conflict`），LRU `256` / TTL `300s`；危险动作及步内 `confirm_token` 预检整批拒 `403 batch_dangerous_action_forbidden`；原生模态框返 `409 modal_intercepted` 附 `modal_hwnd` 与 `failed_at`；支持 `invoke`/`set_value`、`rebind_policy`（滚动/翻页后旧 `element_ref` 返 `409 stale_element_ref`）与 `summary_only`；`GET /health` 增量追加 `p2d` 摘要。
- 新增 `fixtures/p2d_virtual_fixture.html` 与 `fixtures/p2d_video_fixture.html`（零外链）。

## v2.9.0 (P2c)

- 扩展 `uia_worker.py`：新增 `runtime_id_hash`（SHA-256 截断 32 hex）、`probe`（仅在子进程内调用 `SendMessageTimeoutW(WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG|SMTO_BLOCK, timeout_ms)`，有界 `depth<=6`/`visited<=400`）、`invoke`（精确匹配 `runtime_id_hash` 调用 `InvokePattern.Invoke()`，0 次自动重试）、`set_value`（强制前置 `IsPassword` 硬拒 `password_field_blocked` 与 `IsReadOnly` 拒 `value_readonly`，写入后读回比对且不返回/记录明文）。
- 扩展 `agent.py`：新增内存态 `UiaSnapshotStore`（TTL `30000ms`、上限 `32` 条）、`GET /elements` 向后兼容追加 `snapshot_id`/`snapshot_ttl_ms`/`element_ref` 三元组；新增 `POST /uia/probe`（超 `timeout_ms+500ms` 强杀进程树隔离返 `hung_isolated`）、`POST /uia/invoke`（必带 `verify`：`uia_state`/`region_diff`/`auto`，无变化返 `422 noop_detected`）、`POST /uia/set_value`（`value_eq`/`region_diff`/`auto`，密码框 `403 password_field_blocked`）；`GET /health` 增量追加 `p2c` 摘要。
- 新增 `fixtures/form_fixture.html`（原生按钮、空转按钮、普通/密码/只读输入框、自绘 `<canvas role="button">`）。

## v2.8.0 (P2b)

- 扩展 `clipboard_sta.py`：新增 `text` / `image_png_b64`（IHDR 预检防解压缩炸弹，双写 `PNG` + `CF_DIB`）/ `html`（`Version:0.9` 精确 UTF-8 偏移 `CF_HTML`）/ `files`（`CF_HDROP` `fWide=1`）多格式内存快照保全；`GetClipboardSequenceNumber()` 递增校验 + 恢复前序列号与 SHA-256 双校验防覆盖；`snapshot_ttl_ms`（`1000..30000`）过期自动清零释放；保留旧文本 `/clipboard` 100% 兼容。
- 扩展 `security_p1a.py`：新增 `ConfirmStore.verify_and_consume_token()` 与 `TransferFileManager.resolve_hdrop_files()`（严格限 `transfer\` 内常规文件，拦截穿越/UNC/ADS/符号链接/junction，可执行后缀区分返回 `403 forbidden_extension`）。
- 新增 `POST /clipboard/formats`（`files` 强绑单次 `confirm_token`）与 `POST /paste`（前台校验、纯文本 `chunk_chars` 分块、`fallback_type` 默认 `false` 且严禁已发 `Ctrl+V` 后降级 `/type`、可选 `strict_restore` 与 `request_id` 幂等）。
- `GET /health` 增量追加 `p2b` 摘要。

## v2.7.0 (P2a)

- 新增 `GET /displays`（枚举物理显示器 `id/handle/rect_px/rect_norm/dpi_scale/primary`，Per-Monitor V2 DPI 感知，不改系统缩放注册表）。
- 扩展 `GET /health`：新增 `dpi_aware`（实时读取 Win32 线程 DPI 感知上下文）、`displays_count`（`SM_CMONITORS` 无锁快查）、`todesk_service_running`、`last_todesk_probe`（按 `mtime` 缓存，不含输入内容）。
- 新增 `FATAL_HALT_SPEC.md`（致命五档停机报告规范，只做规范不硬解）与 `probe_todesk.py`（ToDesk 三通道 `invoke/click/type` 受控实测脚本）。

## v2.6.0 (P1b)

- 新增 `som_marks.py`（纯 Pillow + stdlib，零新装重依赖，不装 OCR / UI-TARS）。
- 新增 `GET /shot?marks=1`：复用 UIA `/elements` 数据在内存绘制框外编号标注并返回 JSON（`image_b64`、`shot_id`、`marks` 含 `mark/role/name/rect_norm/rect_px/x/y/enabled/checked`）；UIA 空树/不可用明确返 `marks_unavailable` 并提示 `GET /shot?grid=1` + `GET /crop` 降级，不伪造编号。
- 新增 `POST /click_mark`：`shot_id` 绑定 `created_at + 60s TTL + hwnd + 目标 bbox 区域感知哈希（64-bit dHash + 均色 RGB）`；过期、窗口关闭、前台变化或目标区域变化超阈值均拒绝点击（`409 shot_expired` / `foreground_lost`），无关区域变化不误杀。
- `GET /health` 增报 `p1b` 摘要（`som_enabled`、`shot_mark_cache_size`、`shot_ttl_s`）。

## v2.5.0 (P1a)

- 新增 `security_p1a.py`：
  - `ConfirmStore`：绑定式两阶段确认（`SHA256(action|canonical_params|target|nonce|exp)`、CAS 原子单次消费、120s 过期、重放返 `409 confirm_replayed`、`POST /confirm` 禁重传业务参数）。
  - `TransferFileManager`：严格限定 `<repo_root>\transfer\` 单层目录；禁 `.exe/.dll/.bat/.cmd/.ps1/.vbs/.js/.lnk/.msi/.reg/.scr/.com/.hta/.wsf/.inf/.iso/.img` 等后缀与受保护凭据/源码/配置目标；拦截穿越/符号链接/重解析点/ADS/保留设备名；并发=`1`、单文件 `≤20MB`、`20 次/分`、`60MB/分`；读写删均联动 `confirm`；原子写文件；禁 `Content-Disposition`。
- 新增 `clipboard_sta.py`：专用 STA 线程串行剪贴板读写、`OpenClipboard` 重试 3 次、`restore_after_ms` 恢复前 SHA256 校验防覆盖用户新内容（`clipboard_overwritten`）。
- 新增 `POST /batch`：同步返回，`request_id` 15 分钟去重（重启失效），上限 10 步/单步 ≤5s/总超时 ≤20s，危险动作整批拒绝，每步输入前校验前台 hwnd（`foreground_lost`，默认不抢焦点），失败即停不回滚，简化 4 种 `wait` 条件（`text_appears` 返 `not_supported`）。
- 新增 `IME_BASELINE.md`（归档 P0a 实测基线与边界）。
- `agent.py` 设置 `MAX_CONTENT_LENGTH=30MB` 与 `413` JSON 错误处理；`/health` 增报 `p1a` 摘要。

## v2.4.0 (P0b)

- 新增 `uia_worker.py`（独立子进程，`comtypes==1.5.0` 直调 `IUIAutomation`，MTA，不强发 Chromium/Electron 激活信号）。
- 新增 `GET /elements`、局部 `verify`、`GET /shot?grid=1`；按进程树强杀清理超时/崩溃 worker。
- 修正 `SECURITY.md`，锁定 `comtypes==1.5.0` 至 `requirements.txt`，新增 `fixtures/checkbox_fixture.html`。

## v2.3.0 (P0a)

- 严格绑定 `127.0.0.1:8765`、移除打印 TOKEN、`401` JSON 鉴权、Per-Monitor V2 DPI。
- 新增 `GET /windows`、`POST /activate_window`、`GET /crop`；扩展 `GET /health`；固化 `/type` Unicode 注入；锁定 `requirements.txt`。

## v2.2

- /type 改用 SendInput + KEYEVENTF_UNICODE：绕过中文输入法截胡，支持中文/emoji，不碰剪贴板。

## v2.1

- 按代码审查修复：scroll 格数换算、并发互斥 409、/type 控制字符拒绝、角点 FAILSAFE 夹紧、输入校验、TOKEN 至少32字符、单 IP 限流。
