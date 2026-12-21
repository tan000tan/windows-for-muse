# Security

## 网络与鉴权边界

- 服务**代码写死并启动自检**仅绑定 `127.0.0.1:8765`；传入 `0.0.0.0` 等非本机地址或非 `8765` 端口均拒绝启动。对外访问仅经 Tailscale Serve 私有 HTTPS 转发。
- 全部 HTTP 接口强制校验 `X-Token` 请求头（常量时间比对），缺失或错误统一返回 HTTP `401` JSON，不泄露任何细节；单 IP 限流 `120/分钟`。
- TOKEN 仅保存于本机 `token.txt`（至少 32 字符），启动脚本 `start.ps1` 注入环境变量并对日志脱敏；禁止将 TOKEN 写入聊天、代码、日志、报告或 Git。

## 隐私与操作护栏

- 截图（`/shot`、`?grid=1`）、局部裁剪（`/crop`）及 `verify.diff` 验证帧仅在内存处理，不落盘、不缓存到磁盘。
- 日志仅记录时间戳、来源 IP、动作类型与计数/结果状态，不记录截图、输入文本、剪贴板、文件内容或 TOKEN。
- 按键白名单与危险组合黑名单（如 `Alt+F4`、`Ctrl+Alt+Delete`）仅作防误操作护栏，不是安全隔离边界。
- 默认查询路径不强发 Chromium/Electron 无障碍激活信号（不注入 `--force-renderer-accessibility`）；仅在显式调用 `POST /uia/probe` 时在独立 `uia_worker` 子进程内使用 `SendMessageTimeoutW(WM_GETOBJECT, ..., SMTO_ABORTIFHUNG|SMTO_BLOCK, timeout_ms)`，绝不在 HTTP 主线程发同步 `SendMessageW`。
- 独立 UIA 子进程 worker（`uia_worker.py`）不接收 `PC_AGENT_TOKEN`，超时或崩溃按进程树强杀清理。
- 不自动处理验证码、登录或支付；检测到 `ToDesk_Service` 运行时仅在 `/health` 报告，不自动杀用户进程。

## P1a 新增安全机制与能力边界

- **绑定式两阶段 `confirm`（P0-2）**：服务端保存 canonical 参数，绑定 `SHA256(action|canonical_params|target|nonce|exp)`，CAS 原子单次消费，默认/上限 `120s` 过期；`POST /confirm` 只接受 `confirm_id`，拒绝重传或篡改参数。**能力边界**：GUI 层的发送类最终确认服务端无法识别，须由调用方在用户当次确认后才下发。
- **`transfer\` 文件传输隔离（P0-1）**：仅限 `<repo_root>\transfer\` 单层目录；禁可执行/脚本/快捷方式/镜像后缀（含 `.hta/.wsf/.inf/.iso/.img`）与 `token.txt`/源码/启动脚本等配置劫持目标；拦截穿越/符号链接/重解析点/ADS/保留设备名；读写删默认均联动 `confirm`；默认拒覆盖；并发=`1`、单文件 `≤20MB`、速率/字节限流；响应只走 JSON+base64 且设 `X-Content-Type-Options: nosniff`，禁止 `Content-Disposition`。注：未提权修改 NTFS ACL，隔离依赖服务端代码强制校验。
- **剪贴板保全（P0-3）**：全部剪贴板读写经专用 STA 线程串行执行，禁止裸写；`OpenClipboard` 最多重试 `3` 次；`restore_after_ms` 恢复前必校验当前内容 SHA256 == 本服务写入值 SHA256，不等即放弃并报 `clipboard_overwritten`。
- **轻量 `batch`（P1-2）**：`request_id` 15 分钟去重（重启后失效）、上限 `10` 步、单步 `≤5s`、总超时 `≤20s`；含危险/受控动作整批拒绝；每步输入前校验前台 hwnd（`foreground_lost`，默认不抢焦点）；失败即停不假装回滚。
- **SoM 编号与 `shot_id` 防过期（P1-3）**：`GET /shot?marks=1` 仅基于 UIA 数据，空树报 `marks_unavailable`（禁用 OCR 伪造）；`shot_id` 仅在内存保存 `created_at + 60s TTL + hwnd + 目标 bbox 感知哈希（dHash + 均色 RGB）`，不保留图像帧；`POST /click_mark` 点击前重算目标 bbox 哈希，超阈值/过期/前台丢失均拒绝点击。
- **DPI / 多屏与致命五档规范（P2a）**：不修改系统 DPI 缩放注册表；ToDesk 探测脚本仅记录通道状态（不记录输入内容），非管理员拒绝触碰服务（绝不弹 UAC）；致命五档（反作弊/支付/验证码/UAC/锁屏）仅按 `FATAL_HALT_SPEC.md` 停机汇报。
- **多格式剪贴板与粘贴优先（P2b）**：`text`/`html` `<=1MiB`，`image_png_b64` `<=10MiB` 且 `IHDR` 宽高预检 `<=16_777_216` 像素防解压缩炸弹；`CF_HDROP` 严格限定 `transfer\` 内常规文件（拒 UNC/ADS/穿越/重解析点/禁用后缀）并强绑单次 `confirm_token`；恢复前执行 `GetClipboardSequenceNumber()` + SHA-256 双校验防覆盖；`POST /paste` 强校验前台 hwnd 且 `fallback_type` 默认 `false`（禁已发 `Ctrl+V` 后重打）；快照仅存内存、TTL 到期清零，内容不进日志。
- **UIA 预热探针与受控 `invoke`/`set_value`（P2c）**：`WM_GETOBJECT` 仅在独立 `uia_worker` 子进程经 `SendMessageTimeoutW` 发送，卡死超 `timeout_ms+500ms` 按进程树强杀隔离返 `hung_isolated`；`element_ref` 强制三元绑定 `(hwnd, snapshot_id, runtime_id_hash)`（TTL `30s`），失配/过期返 `409 stale_element_ref`，禁坐标或模糊名称盲目回退；`POST /uia/set_value` 在读写前必查 `IsPassword`，命中硬拒 `403 password_field_blocked` 且严禁降级粘贴；`value` 明文绝不进日志或响应；`invoke`/`set_value` 强制动作后 `verify` 防空转并严格 **0 次自动重试**。
- **虚拟列表/弹窗降级与 `/batch` 收口（P2d）**：`POST /batch` 对危险动作或步内夹带 `confirm_token` 预检整批拒 `403 batch_dangerous_action_forbidden`（严禁绕过单步审批）；`request_id` 绑定规范化载荷 SHA-256（LRU `256`/TTL `300s`），同参幂等重放零执行、异参返 `409 request_id_conflict`；Win32 原生模态弹窗通过 `IsWindowEnabled`/`GetLastActivePopup`/`GW_OWNER` 检测并返 `409 modal_intercepted`；滚动与翻页键强制失活当前窗口 UIA `snapshot_id`，杜绝虚拟列表错位复用旧 `element_ref`；局部锚点 `verify` 纯内存执行不落盘；批失败触发 `_release_held_inputs()` 释放按下态修饰键/鼠标键。
- **拖拽/右键/悬停三原语与键鼠释放兜底（P2e）**：三原语严格校验 `0..1000`（越界 `400` 绝不钳制）并统一复用 P2a 单一 DPI 映射器；`POST /drag` 对资源管理器/桌面类强绑单次 `confirm_token` 且对 `C:\`/`Windows`/`System32`/`Program Files`/回收站直拒 `403 restricted_target`（并已将 `drag` 纳入 `/batch` 禁止清单）；`POST /context_menu` 彻底移除任何菜单偏移耦合参数，仅通过 `win32_menu` 与 `local_diff` 双通道检测弹出；`POST /hover` 源码静态审计零点击/按键事件；`/drag`、`/context_menu`、`/batch` 与进程 `atexit` 均接入 `_release_held_inputs()` 并以 `GetAsyncKeyState` 复核无卡键。
- **只读链路诊断与静态应用配置（P2f）**：`GET /diag/route` 纯只读、无参数，禁止修改网卡/路由/Tailscale/服务/防火墙/注册表；外部只读查询强制参数数组 `shell=False` 与 `<=1500ms` 硬超时强杀；返回与 `hints` 禁止泄露公网 IP、Tailscale 私钥/AuthKey、TOKEN 或用户隐私目录；`config/app_profiles.json` 为只读静态配置（无远程写接口），固化的 8 类应用全部强制零注入、零内存读写、零提权、零改 Qt/Electron 开关及致命五档停机红线；不提供任何远程改路由接口。

## 报告漏洞

如发现鉴权绕过、绑定越界、路径穿越、`confirm` 重放/竞态、剪贴板误覆盖、日志泄露 TOKEN/内容、截图落盘或 UIA worker 残留等问题，请勿公开张贴凭据或截图，先通过私密渠道向维护者反馈复现步骤；疑似 TOKEN 泄露时立即停用服务并更换 `token.txt`。
