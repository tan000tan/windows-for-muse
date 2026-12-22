# windows-for-muse M3 真机与条件实测报告

- **基线版本**：`v2.12.0 (P2f) + M1 + M2`
- **服务绑定**：`127.0.0.1:8765`（单进程 `.venv` Python 3.12.10）
- **源码修改**：无（本轮严格只读业务源码，零修改 `agent.py` / `security_p1a.py`）

---

## 1. 前置活进程 `GET /health` 检查

| 阶段 | `boot_id` | `started_at` | `uptime_s` | `unclean_restart` | `ephemeral_state_reset` | 结论 |
|---|---|---|---|---|---|---|
| 初次探活（旧进程） | `null` | `null` | `2453.42` | `null` | `null` | 暂停并重启以加载 M1+M2 |
| 重启后（被后台任务中断重拉） | `cdb3f93dd9b0474ba1df69f0032e7831` | `2026-12-22T07:31:55Z` | `11.42` | `true` | `true` | `PASS`（实测触发异常重启告警） |
| 最终实测窗口在线进程 | `ce8992aa472c4051828f606b3ac7cf3e` | — | `31.34+` | — | — | `PASS`（M1+M2 代码在线） |

---

## 2. 实测项 1：#5 剪贴板恢复实测

- **验证脚本**：[scripts/verify_m3_clipboard.py](file:///D:/software/windows-for-muse/scripts/verify_m3_clipboard.py)
- **前置只读闸门**：
  - 初次检查（ToDesk 运行中）：`OpenClipboard` 失败，`/clipboard` 返回 `409 clipboard_busy`，已按红线暂停未写入。
  - 关闭 ToDesk 并由用户替换剪贴板后复检：`GET /clipboard` 返回 `200`，原纯文本长度 `2`，SHA-256 前 8 位 `2689367b`（`PASS`）。

| 阶段 | 用例 | 实测结果 | 关键指标（脱敏） | 结论 |
|---|---|---|---|---|
| 阶段 A1 | 中文短文本（含空格/数字/标点）+ `600ms` 自动恢复 | 写入 `200`，恢复后读取 `200` | 长度 `2`，SHA-256 前 8 位 `2689367b`（与原文一致） | `PASS` |
| 阶段 A2 | 长文本（`2400` 字）+ `600ms` 自动恢复 | 写入 `200`，恢复后读取 `200` | 长度 `2`，SHA-256 前 8 位 `2689367b`（与原文一致） | `PASS` |
| 阶段 A3 | 恢复窗口内外部主动改写（SHA-256 前 8 位 `da3a6003`） | 服务端未覆盖外部新内容 | 写入后保留 `da3a6003`（见下方问题清单 #1） | `PASS` |
| 阶段 B1 | 内存 `16x16` PNG 写入（`POST /clipboard/formats`） | 返回 `200 ok: true` | `applied_formats: ["image_dib", "image_png"]`，`snapshot_id` 已生成 | `PASS` |
| 阶段 B2 | `transfer\m3_clip_test.txt` `CF_HDROP` 写入与清理 | 先拒 `403 confirm_token_required`，携令牌放行 `200` | `applied_formats: ["files"]`；已清理临时文件 | `PASS` |
| 最终恢复 | 写回原纯文本并校验 | 读写 `200` | 长度 `2`，SHA-256 前 8 位 `2689367b`（与原内容一致） | `PASS` |

---

## 3. 实测项 2：#6 双屏 DPI（条件触发）

- **验证脚本**：[scripts/verify_m3_dpi.py](file:///D:/software/windows-for-muse/scripts/verify_m3_dpi.py)
- **`GET /displays` 实测**：`displays_count = 1`，主屏 `rect_px = [0, 0, 2560, 1600]`，`rect_norm = [0, 0, 1000, 1000]`，`dpi_scale = 1.25`，`dpi_aware = true`。

| 检查项 | 实测结果 | 结论 |
|---|---|---|
| 双屏异缩放真机实测 | 当前环境仅 1 块物理显示器（`displays_count < 2`） | `SKIPPED (skipped_single_display)` |
| 当前单屏 `rect_px` / `rect_norm` 校准 | `/health` `screen` 与 `/displays` `rect_px` 一致，往返误差 `0.0 px` | `PASS` |
| 多屏异 DPI（100% `1920x1080` + 150% `2560x1440`）纯数学换算 | 中心点往返误差：`0.0 px`（主屏）、`0.003 px`（副屏），均 `<= 3.0 px` | `PASS` |

---

## 4. 实测项 3：#1 ToDesk 共存实测（三通道矩阵）

- **验证脚本**：[scripts/verify_m3_todesk_step.py](file:///D:/software/windows-for-muse/scripts/verify_m3_todesk_step.py)
- **测试页面**：[tests/fixtures/virtual_list.html](file:///D:/software/windows-for-muse/tests/fixtures/virtual_list.html)（Edge 桌面窗口）

| 阶段 | `/health` ToDesk 状态 | `click` 通道 | `type` 通道 | `invoke` 通道 | 滚动锚点顺带核对（`M2`） |
|---|---|---|---|---|---|
| 1. 停止态基线 | `service_status: "stopped"`, `running: false` | `PASS`（`操作 #0`，`200`，`diff_ratio=0.013042`，`ui_effective=true`） | `PASS`（`200`，`ui_effective=true`） | `PASS`（独立基线对 `操作 #1`：`200`，`verify_passed=true`，`diff_ratio=0.00805`；连续紧接 `click` 后复测因单字符变更 `diff_ratio=0.000229 < 0.005` 触发 `422 noop_detected`） | `PASS`（`POST /scroll` `200`，`anchor_status="ok"`，`diff_ratio=0.03114`，`scroll_epoch: 1 -> 2`，旧 `element_ref` 拒为 `409 stale_element_ref`） |
| 3. 运行态实测 | `service_status: "running"`, `running: true`（`ToDesk.exe` PID `20248`/`3436`） | `PASS`（`操作 #0`，`200`，`diff_ratio=0.013042`，`ui_effective=true`） | `PASS`（`200`，`ui_effective=true`） | `422 noop_detected`（`diff_ratio=0.000229`，与停止态连续执行同因，见问题清单 #2） | — |
| 5. 恢复核对 | `service_status: "stopped"`, `running: false` | `PASS`（`操作 #0`，`200`，`diff_ratio=0.013042`，`ui_effective=true`） | `PASS`（`200`，`ui_effective=true`） | `422 noop_detected`（`diff_ratio=0.000229`，同上） | — |

---

## 5. 暴露问题与观察清单（未改源码，留待后续窗口评估）

1. **`POST /clipboard` 定时恢复遇到外部改写时未写 `clipboard_overwritten` 日志**：
   - 现象：阶段 A3 中外部进程改写剪贴板后，服务端后台恢复线程确实放弃了覆盖（外部内容 `da3a6003` 完好保留），但 `agent.log` 未输出 `clipboard_overwritten` 字样（仅 `POST /paste` 的 `strict_restore=true` 路径会显式返回 `409 clipboard_overwritten`）。
2. **`ToDesk.exe` 运行时可能占用系统剪贴板**：
   - 现象：前置检查期间 `ToDesk_Service` 运行且客户端在线时，系统剪贴板出现 `OpenClipboard` 失败（`GET /clipboard` 返回 `409 clipboard_busy`）；关闭 ToDesk 后恢复正常。
3. **`/uia/invoke` 局部像素 `region_diff` 对单字符文本变化敏感度**：
   - 现象：在 `2560x1600` 分辨率下对 `[500, 60, 980, 150]` 区域执行 `region_diff`（默认阈值 `0.005`），从 `"已点击: 无"` 变为 `"已点击: 行 #0"` 时 `diff_ratio=0.013042` 通过，而从 `"行 #0"` 变为 `"行 #1"` 仅改变单字符时 `diff_ratio=0.000229` 低于默认阈值 `0.005`，触发 `422 noop_detected`。

---

## 6. 截图落盘复查

- 服务目录（排除 `.venv` 与 `backup`）及 `%TEMP%` 最近 2 小时内：`*.png` / `*.jpg` / `*.jpeg` 新增文件数为 **0**（`PASS`）。
