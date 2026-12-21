# ToDesk 三通道实测报告（P2a 基线）

记录时间：`2026-12-22T00:04:46+0800`  
机器配置：单屏 `\\.\DISPLAY1` `2560×1600`（`120 DPI` / `125%` 缩放），`windows-for-muse v2.7.0 (P2a)`  
数据文件：[todesk_probe.json](todesk_probe.json)（仅记通道状态，不含任何输入明文或凭据）

## 1. 基线结果（`ToDesk_Service = Stopped`）

| 通道 | 调用路径 | API/调用结果 | 目标控件是否生效 | 耗时 (ms) |
|---|---|---|---|---:|
| `invoke` | 直调 `IUIAutomationInvokePattern.Invoke()`（原生 Win32 `BUTTON`） | `ok=true` | `effect_received=true` | `205.7` |
| `click` | `POST /click`（原生 Win32 `BUTTON`） | `HTTP 200`, `api_ok=true` | `effect_received=true` | `58.0` |
| `type` | `POST /type`（`SendInput + KEYEVENTF_UNICODE` → 原生 Win32 `EDIT`） | `HTTP 200`, `api_ok=true` | `exact_match=true`（`12/12`） | `214.3` |

## 2. `ToDesk_Service = Running` 受控短开短关结果

**状态：`blocked_requires_admin`（未执行，未提权、未弹 UAC）**

实测依据（`sc.exe sdshow ToDesk_Service` 与当前会话权限）：
- `current_shell_is_admin = False`
- `ToDesk_Service` SDDL：`D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)(A;;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;BA)(A;;CCLCSWLOCRRC;;;IU)(A;;CCLCSWLOCRRC;;;SU)`
- `IU` / `SU` 仅具查询权限（`CCLCSWLOCRRC`），启停权限（`RP` / `WP`）仅授予 `SYSTEM` 与 `Administrators`。
- 按强约束（禁提权、致命五档 UAC 停机规范），未强启 `ToDesk_Service`，服务与进程始终维持停止态（`ToDesk_Service = Stopped`、`ToDeskAudio_DrvSetting = Stopped`、`todesk_process_count = 0`）。

## 3. 如需人工补测 `Running` 态三通道拦截矩阵

在确保 `windows-for-muse` 服务正在运行的前提下，由你在**管理员 PowerShell** 中手动执行（脚本 `try/finally` 保证测完必停回 `Stopped`，且不记录输入内容）：

```powershell
& '.\.venv\Scripts\python.exe' '.\probe_todesk.py' --mode todesk-cycle
```

执行后 `/health` 的 `last_todesk_probe` 将按文件 `mtime` 自动刷新，同时确认输出中 `final_service_status == "stopped"`。
