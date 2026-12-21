# windows-for-muse

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

**让云端 AI 个人助手看图操控你的 Windows 电脑。**

> A tiny local service that lets your Muse personal agent see and control your Windows PC — screenshot, click, scroll, type, and keys.

## 一句话安装

把这个仓库链接发给你的 Muse，说：

```text
按这个仓库把 Windows 电脑操控服务接进来：https://github.com/tan000tan/windows-for-muse
```

<!-- TODO(截图): docs/demo.gif，拍摄清单见整改报告 -->

## 这是什么 / 能做什么

Muse 自带的电脑操控只能读控件树：按钮、输入框能点，**纯图片区域点不了**（抖音表情包面板就是这样翻车的），浏览器截图也拿不到像素。本仓在本机跑一个极小服务，补齐真实截图像素与归一化坐标操控：

- **真实截图（`GET /shot`）**：返回 JPEG 截图（宽 ≤ 1280），让助手直接看清画面与纯图片区域。
- **归一化坐标点击（`POST /click`）**：按 0–1000 归一化坐标点击，支持左右中键与双击，与显示缩放无关。
- **滚轮与滚动（`POST /scroll`）**：`amount` 按格数（-20～20）换算，可带目标坐标。
- **Unicode 打字（`POST /type`）**：Windows 下用 `SendInput` + `KEYEVENTF_UNICODE` 注入，绕过中文输入法截胡，直接输入中文/emoji，不碰剪贴板并拒绝控制字符。
- **受控按键（`POST /key`）**：按键/组合键走白名单 + 危险组合黑名单；另有 `GET /health` 健康检查，全请求校验 `X-Token`，并发操作返回 409，单 IP 限流 120/分钟。

## 实测状态

| 功能 | 状态 |
|---|---|
| `GET /health` 健康检查与屏幕尺寸 | ✅ 已实测 |
| `GET /shot` 截图（JPEG，宽 ≤ 1280） | ✅ 已实测 |
| `POST /click` 归一化坐标点击 | ✅ 已实测（v2.1 本机 16/16 验证） |
| `POST /scroll` 滚轮按格数滚动 | ✅ 已实测（v2.1 本机 16/16 验证） |
| `POST /type` Unicode 注入中文/emoji | ✅ 已实测（v2.2 更新） |
| `POST /key` 白名单 + 危险组合黑名单 | ⏳ 未单列实测结果（代码已实现） |
| 锁屏状态操控 | ❌ 不支持（锁屏时无法操作） |

## 快速开始

### 前置条件

- Windows 10/11 与 Python 环境
- 若需从云端助手远程接入：Tailscale 等私有网络（不要暴露公网）

### 步骤

1. 安装依赖并启动服务（默认只绑 `127.0.0.1:8765`）：
   ```powershell
   pip install flask pyautogui pillow
   python agent.py
   ```
2. 启动后窗口会打印随机 TOKEN（至少 32 字符）；**启动后立即最小化窗口**，避免截图把 TOKEN 截进去。
3. 若要让云端助手连进来，仅绑定 Tailscale 私有地址并在 Tailscale ACL 里限制仅助手设备可访问 8765：
   ```powershell
   $env:PC_AGENT_HOST = "100.x.y.z"   # Tailscale 分配的地址，不要 0.0.0.0
   python agent.py
   ```
4. 用完后按 `Ctrl+C` 关闭服务。

## 实测踩过的坑

1. **中文输入法截胡打字**：拼音候选框会吃掉空格和数字。v2.2 起 `/type` 改用 Unicode 注入解决，顺带支持中文。
2. **ToDesk 等远控服务拦截模拟键鼠**：`ToDesk_Service` 运行时所有模拟输入失效，用 `windows-for-muse` 前先停掉它。
3. **滚轮单位**：Windows 一个刻度是 `WHEEL_DELTA=120`，`amount` 要按格数换算。
4. **角点 FAILSAFE**：坐标夹紧避开屏幕四角，鼠标甩左上角可紧急中止。
5. **显示缩放**：坐标用 0–1000 归一化，200% 缩放也不偏。

## 安全说明

看图 + 任意点击 + 键盘输入 = **完整桌面控制权**。按键白名单只是防误操作护栏，不是安全隔离。

- **凭据存储**：TOKEN 仅在启动时随机生成并打印于本机终端，不进聊天、不进 Git、不进截图；怀疑泄露直接重启换新。
- **谁能调用**：所有请求必须携带 `X-Token` 请求头；仅绑定 `127.0.0.1` 或 Tailscale 私有 IP，**永远不要 `0.0.0.0`、不要公网映射、不要内网穿透到公网**。
- **陌生人/外部访问**：通过 Tailscale ACL 限制仅你自己的助手设备可访问 8765 端口；手动启停，用完即关，锁屏时无法操作。

真实使用中踩到的坑最受欢迎，见 [CONTRIBUTING.md](CONTRIBUTING.md)；安全问题看 [SECURITY.md](SECURITY.md)。觉得有用就点个 Star。

> 社区项目，非 Muse 官方项目。

## Muse 桥接系列

| 仓库 | 一句话 |
|---|---|
| [windows-for-muse](https://github.com/tan000tan/windows-for-muse) | 让 Muse 看图操控你的电脑 |
| [wechat-for-muse](https://github.com/tan000tan/wechat-for-muse) | 让 Muse 住进微信 |
| [amap-for-muse](https://github.com/tan000tan/amap-for-muse) | 让 Muse 会用高德地图 |
| [qq-for-muse](https://github.com/tan000tan/qq-for-muse) | 让 Muse 住进 QQ |

## License

MIT
