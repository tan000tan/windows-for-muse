# windows-for-muse

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

**让云端 AI 个人助手能看图并优先通过 UIA 控件树操控你的 Windows 电脑。** 本机跑一个瘦服务，提供窗口枚举/激活、UIA 无障碍元素查询、局部放大、坐标网格图、局部动作验证、绑定式两阶段 `confirm`、受限 `transfer\` 文件传输、专用 STA 剪贴板保全、轻量批量、坐标点击、滚动、Unicode 打字与按键。

当前版本：`v2.13.0 (M1–M5 稳定性、安全与实测加固)`

## 接口

| 接口 | 说明 |
|---|---|
| `GET /health` | 独立无锁健康检查：屏幕尺寸、版本、`dpi_aware`、`displays_count`、前台窗口、`ToDesk_Service` 状态（含 `todesk_service_running` 与 `last_todesk_probe`）、输入法状态、`uia`、可选组件、内存占用与 `p1a`/`p1b`/`p2b`/`p2c`/`p2d`/`p2e`/`p2f` 摘要 |
| `GET /displays` | 枚举显示器与各屏 `rect_px`、`rect_norm`（相对主屏基准）、`dpi_scale`、`primary`（无锁，不改系统缩放注册表；失败返 `display_query_failed`） |
| `GET /shot` | 主屏截图（JPEG 二进制，宽 ≤1280，最长边 ≤1600，纯内存不落盘）；`?grid=1` 返回叠加 `0-1000` 坐标网格与刻度的截图；`?marks=1` 基于 UIA `/elements` 数据绘制框外编号标注并返回 JSON（`image_b64` + `shot_id` + `marks` 清单，无 `rect` 含糊字段）；UIA 空树/不可用时返 `200 {ok:false, error:"marks_unavailable"}` 并提示降级 `grid`+`crop`，不用 OCR 伪造 |
| `POST /click_mark` | 传 `shot_id` + `mark`（可选 `button`/`double`/`verify`）按编号点击；校验 `shot_id` 时效（`60s`）、绑定窗口前台一致及目标 bbox 感知哈希（`64-bit dHash` 汉明距离 `>8` 或均色 RGB 漂移 `>18`），过期或目标区域变化拒点并返 `409 shot_expired`（无关区域变化不误杀） |
| `GET /crop` | 局部裁剪放大（参数 `x,y` 中心、`w,h` 默认 `200×200` 均为 0-1000 归一化；`scale` 默认 `2`、范围 `0.5-4`、输出最长边 ≤1600）。返回 JSON：`image_b64` (JPEG) + `rect_norm`/`rect_px`/`offset_px`/`scale_x`/`scale_y`/`clamped`/`formula` |
| `GET /windows` | 枚举可见顶层窗口（含 `handle`/`title`/`app`/`foreground`/`rect_norm`/`rect_px`/`minimized`） |
| `POST /activate_window` | 传 `handle` 或 `title_contains`（二选一），激活并轮询验证前台上限 2 秒；失败返回 `409 foreground_required` |
| `GET /elements` | 独立子进程 worker 经 `comtypes` 直调 `IUIAutomation` 查询可见可交互控件（`max_depth` 默认 `4` 上限 `6`，`limit` 默认 `100` 上限 `200`，`timeout` 默认 `2.5s`）。向后兼容旧字段，**新增**顶层 `snapshot_id`/`snapshot_ttl_ms`（默认 `30000ms`）与每元素三元组 `element_ref: {hwnd, snapshot_id, runtime_id_hash}` |
| `POST /uia/probe` | 独立 `uia_worker` 内发送非阻塞 `SendMessageTimeoutW(WM_GETOBJECT, ..., SMTO_ABORTIFHUNG\|SMTO_BLOCK, timeout_ms)` 预热探针（`timeout_ms` `500..2000`），返 `state: "ready"\|"empty"\|"timeout"\|"hung_isolated"`、`wm_getobject_ok`、`root_accessible`；卡死超 `timeout_ms+500ms` 强杀进程树隔离，不拖垮主线程与 `/health` |
| `POST /uia/invoke` | 强绑定 `element_ref` 三元组的 `InvokePattern.Invoke()`（`timeout_ms` `500..3000`，必传 `verify`：`uia_state`\|`region_diff`\|`auto`）；过期/失配返 `409 stale_element_ref`，失焦返 `409 foreground_lost`，无 `InvokePattern` 返 `422 pattern_unsupported`，无变化返 `422 noop_detected`，严格 **0 次自动重试** |
| `POST /uia/set_value` | 强绑定 `element_ref` 三元组的 `ValuePattern.SetValue()`（`value` `<=10000` 字，默认 `verify.mode="value_eq"`）；`IsPassword=True` 硬拒 **`403 password_field_blocked`**（禁降级、禁记明文），只读返 `422 value_readonly`，回读不符返 `422 noop_detected`，严格 **0 次自动重试** |
| `POST /click` / `/scroll` / `/type` / `/key` | 旧接口兼容，均支持可选局部 `verify`；`/type` 固化 `SendInput + KEYEVENTF_UNICODE` 逐字注入。`POST /scroll` 额外兼容 P2d 局部锚点 `verify`（`anchor_region`/`diff_region`/`threshold` `0.001..0.5`/`max_anchor_drift` `0..0.5`，未达标返 `422 verify_failed`/`422 anchor_drift`，纯内存不落盘，不设独立 `/scroll_verify`），并在滚动后使当前窗口旧 UIA `element_ref` 快照失活 |
| `POST /confirm` | 两阶段绑定确认：仅接受 `{"confirm_id": "..."}`（拒重传任何业务参数），绑定 `SHA256(action\|canonical_params\|target\|nonce\|exp)`，CAS 原子单次消费，默认/上限 `120s` 过期作废 |
| `GET` / `POST` / `DELETE /file` | **仅限** `transfer\` 单层目录内普通数据文件；读写删默认均联动 `confirm`；默认拒覆盖（`409 file_exists`）；禁 `.exe/.dll/.bat/.cmd/.ps1/.vbs/.js/.lnk/.msi/.reg/.scr/.com/.hta/.wsf/.inf/.iso/.img` 等扩展名与 `token.txt`/源码/启动脚本等配置目标；拦截穿越/符号链接/重解析点；并发=`1`、单文件 `≤20MB`、`20 次/分` 与 `60MB/分` 限流；只走 JSON+base64，禁 `Content-Disposition` |
| `GET` / `POST /clipboard` | 保留 v2.7.0 文本接口兼容；专用 STA 线程串行执行，`OpenClipboard` 最多重试 `3` 次 |
| `POST /clipboard/formats` | 多格式剪贴板内存快照保全：`items` 支持 `text`（`<=1MiB`）/`html`（`<=1MiB` 精确 UTF-8 偏移 `CF_HTML`）/`image_png_b64`（`<=10MiB` 且 `IHDR` 预检像素 `<=16_777_216`，双写 `PNG`+`CF_DIB`）/`files`（`1..20` 个 `transfer\` 内常规文件，禁可执行后缀/穿越/UNC/ADS/符号链接，强绑单次 `confirm_token`）；写入校验 `GetClipboardSequenceNumber()` 递增；返 `snapshot_id`/`applied_formats`/`seq_after`/`expires_at_ms` |
| `POST /paste` | 粘贴优先（`Ctrl+V`）：强校验 `GetForegroundWindow()==target_hwnd`（失焦返 `409 foreground_lost`）；支持纯文本 `chunk_chars`（`200..4000`）分块粘贴；`fallback_type` 默认 `false`（禁已发 `Ctrl+V` 后降级 `/type`）；恢复前执行序列号 + SHA-256 双校验防覆盖用户新内容（默认 `skipped_user_modified`，`strict_restore=true` 返 `409 clipboard_overwritten`） |
| `POST /batch` | 批量收口（P2d，同步返回）：`request_id` 必填（LRU `256` / TTL `300s`，同参返 `idempotent_replay:true`，异参返 `409 request_id_conflict`）；上限 `20` 步、`step_timeout_ms` `500..5000`（默认 `2000`）；危险动作/`confirm_token` 预检整批拒 **`403 batch_dangerous_action_forbidden`**（含 `drag`）；支持 `target_hwnd`、`abort_on_modal`（默认 `true`，Win32 原生模态框返 **`409 modal_intercepted`** 附 `modal_hwnd` 与 `failed_at`）、`rebind_policy`（默认 `"fail"`，滚动/翻页后复用旧 `element_ref` 返 **`409 stale_element_ref`**）、`summary_only` 及 `invoke`/`set_value` 步骤；复用局部锚点 `verify`；中断与退出均触发统一键鼠释放兜底，不回滚不可逆副作用 |
| `POST /drag` | 受控拖拽原语（P2e）：必填 `target_hwnd`、`from_norm`/`to_norm`（复用 P2a 单一 DPI 映射器，严格 `0..1000` 越界 `400` 绝不钳制）；可选 `button`（`left`/`right`）、`steps`（`6..20`，默认 `10`）、`hold_ms`（`50..500`，默认 `100`）、`verify`（`diff_region`/`threshold`）；目标为资源管理器/桌面类（`CabinetWClass`/`Progman`/`WorkerW`）强绑单次 `confirm_token`（缺/错返 `403`），命中 `C:\`/`Windows`/`System32`/`Program Files`/回收站直拒 `403 restricted_target`；超 `steps*50+hold_ms+2000ms` 强释返 `408 timeout`；全程 `try/finally` 释放并用 `GetAsyncKeyState` 复核无卡键；**0 次自动重试** |
| `POST /context_menu` | 右键菜单双通道原语（P2e）：必填 `target_hwnd`、`x_norm`、`y_norm`（严格 `0..1000`）；可选 `detect_timeout_ms`（`100..1500`，默认 `500`）；**严禁任何菜单偏移耦合参数**；`win32_menu`（`GUI_INMENUMODE`/`GUI_POPUPMENUMODE`/`#32768`/XAML popup）与 `local_diff` 双通道兜底，未检出返 `422 menu_not_detected`；菜单选择仅由独立 `/key` 或 `/shot`+`/click_mark` 完成；**0 次自动重试** |
| `POST /hover` | 纯指针悬停原语（P2e）：必填 `target_hwnd`、`x_norm`、`y_norm`（严格 `0..1000`）；可选 `hold_ms`（`100..2000`，默认 `400`）、`verify_region` 与 `threshold`（默认 `0.005`）；**源码零点击/按键事件**；返 `hovered_ms` 及可选 `diff_ratio`/`verify_passed`，未达标返 `422 verify_failed`；**0 次自动重试** |
| `GET /diag/route` | 纯只读链路与安全基线诊断（P2f）：无参数，校验 `127.0.0.1:8765` 回环绑定、`transfer` 规范目录、可执行后缀黑名单、`ToDesk_Service` 只读状态、`tailscale serve status` 与 TUN 适配器只读状态（外部子进程强制参数数组 `shell=False`、超时 `<=1500ms` 强杀置 `unknown` 仍返 `200`，禁止泄露公网 IP/私钥/TOKEN/隐私目录）以及只读 `config/app_profiles.json`（缺失/损坏置 `app_profiles_version="invalid"` 并在 `hints` 告警）；**无任何路由修改接口** |

所有接口统一校验 `X-Token` 请求头，缺失或错误返回 HTTP `401` JSON（不泄露细节）。单 IP 限流 `120/分钟`。矩形一律使用 `rect_norm`（0-1000）和 `rect_px`（物理像素）双字段。

## 依赖与启动

依赖隔离在服务目录 `.venv` 中，版本锁定于 `requirements.txt`：

```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1
```

服务**严格写死并启动自检**只绑 `127.0.0.1:8765`；传入非 `127.0.0.1` 的 `PC_AGENT_HOST`（如 `0.0.0.0`）或非 `8765` 的 `PC_AGENT_PORT`、或 `PC_AGENT_TOKEN` 缺失/不足 32 字符时拒绝启动。对外访问仅经 Tailscale Serve HTTPS 转发。

## 安全与已知边界（P1a）

- **重启失效边界**：服务重启后，内存中保存的 `batch` `request_id` 去重缓存、待消费 `confirm_id`、`shot_id` 标注缓存及剪贴板定时恢复任务均会失效。
- **confirm 能力边界**：本服务不提供关机/重启/注销/格式化/改系统设置或任意 shell 接口；可拦截的危险操作限于服务端可识别动作（如 `transfer\` 读写/覆盖/删除、`key` 危险组合黑名单）。发送类最终确认（如在聊天/邮件 GUI 点「发送」）在 GUI 层服务端**无法识别**，不假装能拦，须由调用方在用户当次确认后才下发。
- **`transfer\` 目录隔离**：代码层严格封死单层路径规范化、后缀/文件名黑名单与重解析点校验；未提权修改 Windows NTFS ACL（父目录继承 `Authenticated Users: Modify`）。
- **致命五档停机规范**：见 [FATAL_HALT_SPEC.md](FATAL_HALT_SPEC.md)（反作弊/支付/验证码/UAC/锁屏明确不做自动化，遇即停机交人工）。
- **ToDesk 共存探测**：见 [TODESK_PROBE_REPORT.md](TODESK_PROBE_REPORT.md) 与 [probe_todesk.py](probe_todesk.py)；仅记录通道状态，不记输入内容，测完必恢复 `ToDesk_Service=Stopped`。
- **IME 边界**：见 [IME_BASELINE.md](IME_BASELINE.md)（微软拼音正常/残留组字边界、微信输入法未安装未验证、Win11 `IMC_GETOPENSTATUS` 滞留）。
- **未安装重依赖**：未安装 OCR 或 UI-TARS。`GET /shot?marks=1` 仅在 UIA 可用时绘制编号，空树一律报 `marks_unavailable`。
- 截图、网格图、标注图、裁剪与验证帧仅在内存处理不落盘；`shot_id` 缓存仅存哈希与坐标元数据，不存图像帧；日志不记截图、输入文本、剪贴板、文件内容或 TOKEN。

## Muse 桥接系列

| 仓库 | 一句话 |
|---|---|
| [windows-for-muse](https://github.com/tan000tan/windows-for-muse) | 让 Muse 看图操控你的电脑 |
| [wechat-for-muse](https://github.com/tan000tan/wechat-for-muse) | 让 Muse 住进微信 |
| [amap-for-muse](https://github.com/tan000tan/amap-for-muse) | 让 Muse 会用高德地图 |
| [qq-for-muse](https://github.com/tan000tan/qq-for-muse) | 让 Muse 住进 QQ |
| [deepseek-for-muse](https://github.com/tan000tan/deepseek-for-muse) | 让 Muse 把长文本阅读与报告生成外包给 DeepSeek（非 agent） |
| [gemini-for-muse](https://github.com/tan000tan/gemini-for-muse) | 让 Muse 调用 Gemini 分担审查、编码与日常任务 |

## License

MIT
