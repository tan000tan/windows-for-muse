# windows-for-muse M4 三款真实应用只读与合规降级实测报告

- **基线版本**：`v2.12.0 (P2f) + M1 + M2`（M3 已完成）
- **服务绑定**：`127.0.0.1:8765`（单进程 `.venv` Python 3.12.10）
- **前置 `/health`**：`boot_id: "ce8992aa472c4051828f606b3ac7cf3e"`，`started_at: "2026-12-22T08:14:33Z"`，初始常驻内存 `44.57 MB`（上限 `300 MB`），实测期间 `todesk_service_running: false`
- **探测脚本**：[scripts/probe_m4_app.py](file:///D:/software/windows-for-muse/scripts/probe_m4_app.py)（全程零写操作、零键鼠注入、零截图落盘、隐私标题脱敏）

---

## 1. 三款应用实测对照表

| 应用 | 窗口识别（`app` / `handle` / 尺寸） | `POST /uia/probe` | `GET /elements` 状态与耗时 | 节点数与 `role` 分布 | 并发 `/health` 延迟 | 内存变化（`rss_mb`） | `GET /shot?grid=1` & `GET /crop` 可读性 |
|---|---|---|---|---|---|---|---|
| **微信桌面版 4.x** | `Weixin.exe` / `722910` / `2560x1540`（标题已脱敏） | 未传 `hwnd`（`400 bad_params`，`16.4 ms`） | `200 ok: true`，`60.66 ms` | **26**（`button: 25`, `edit: 1`，`truncated: false`） | `19.91 ms`（`all_ok: true`） | `46.84 -> 65.55 MB` | `shot?grid=1` `140370 B` `1280x800`（`stddev ~38.5`，可读）；`crop` `17197 B`（中心聊天空白区 `stddev 1.7`） |
| **Epic Games 启动器** | `EpicGamesLauncher.exe` / `395446` / `2560x1540`（`Epic Games Launcher`） | `200`，`40.91 ms`，`state: "ready"`，`wm_getobject_ok: true` | `200 ok: true`，`65.24 ms` | **16**（`button: 7`, `tabitem: 2`, `listitem: 6`, `menuitem: 1`，`truncated: false`） | `16.95 ms`（`all_ok: true`） | `49.91 -> 66.23 MB` | `shot?grid=1` `193551 B` `1280x800`（`stddev ~68`，可读）；`crop` `81280 B`（`stddev ~76`，可读） |
| **SolidWorks 2026 SP4.1** | `SLDWORKS.exe` / `68790` / `2560x1540`（`SOLIDWORKS Design Standard 2026 SP4.1 - 仅供学术使用`） | `200`，`67.83 ms`，`state: "empty"`，`wm_getobject_ok: true` | `200 ok: false`，**`uia_empty`**，`51.61 ms` | **0**（`{}`） | `37.5 ms`（`all_ok: true`） | `51.17 -> 66.63 MB` | `shot?grid=1` `114829 B` `1280x800`（`stddev ~26`，可读）；`crop` `34252 B`（`stddev ~19`，可读） |

---

## 2. 合规绕行推荐链与明确边界

1. **微信桌面版 4.x（`Weixin.exe`）**：
   - **实测特征**：外层与主要交互入口（25 个 `button` + 1 个 `edit`）可被 UIA 快速枚举（`60.66 ms`），但聊天内容流与部分自绘区需依赖视觉定位。
   - **合规推荐链**：`GET /elements`（优先定位基础按钮/输入框）→ `GET /shot?grid=1` + `GET /crop` 局部放大核验；**严禁**对聊天消息发送自动点击、自动发送或修改客户端内存/Qt 闸门，涉及发送消息必须由人工当次确认。
2. **Epic Games 启动器（`EpicGamesLauncher.exe`）**：
   - **实测特征**：外层框架暴露 16 个 UIA 控件（`ready`，`65.24 ms`），内嵌 CEF/游戏卡片等自绘内容由 `shot?grid=1` + `crop` 高对比度帧兜底。
   - **合规推荐链**：`GET /elements`（导航/标签页）→ `GET /shot?grid=1` + `GET /crop` 定位卡片与按钮。**致命五档边界**：遇到登录态失效、人机验证码（CAPTCHA）或支付结算页，**立即停机交人工**，严禁自动绕过。
3. **SolidWorks 2026 SP4.1（`SLDWORKS.EXE`）**：
   - **实测特征**：虽然 `WM_GETOBJECT` 有响应，但 `POST /uia/probe` 返回 `state: "empty"`，`GET /elements` 返回 **`uia_empty`（0 节点，耗时 `51.61 ms`，不拖垮 `/health`）**；`shot?grid=1` 与 `crop` 菜单/图标可读。
   - **合规推荐链与边界**：
     - 顶层菜单/工具栏交互：**降级走 `GET /shot?grid=1` + `GET /crop` 局部核验**（不依赖 `marks=1`，因 UIA 为空树）。
     - **3D 视口建模/特征树修改/装配体操作**：**严禁纯 GUI 盲点**，应走 SolidWorks 官方 API / 插件 / 工程脚本接口（非本服务纯 GUI 自动化范围），严禁修改真实模型、保存或关闭未确认文档。

---

## 3. 暴露问题清单与零截图落盘复查

- **暴露问题清单**：
  1. `POST /uia/probe` 缺少 `hwnd` 参数时返回 `400 bad_params`（微信步骤初次调用未传 `hwnd` 时触发；补充 `hwnd` 后 Epic 与 SolidWorks 均正常返回 `200`）。
  2. SolidWorks 2026 SP4.1 虽返回 `wm_getobject_ok: true` / `root_accessible: true`，但交互控件树为空（`uia_empty`），验证了 `config/app_profiles.json` 中强制降级至 `grid + crop` 的必要性。
- **零截图落盘复查**：
  - 服务目录（排除 `.venv` 与 `backup`）及 `%TEMP%` 最近 2 小时内：`*.png` / `*.jpg` / `*.jpeg` 新增文件数为 **0**（`PASS`）。
