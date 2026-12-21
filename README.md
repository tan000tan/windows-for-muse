# windows-for-muse

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

**让云端 AI 个人助手能看图操控你的 Windows 电脑。** 本机跑一个极小服务，提供截图、坐标点击、滚动、打字、按键；助手看截图定位，点纯图片区域（表情包面板、游戏画面）也不怕。

> A tiny local service that lets your Muse personal agent see and control your Windows PC: screenshot, coordinate click, scroll, Unicode typing, keys.

## 为什么需要它

Muse 自带的电脑操控只能读控件树：按钮、输入框能点，**纯图片区域点不了**（抖音表情包面板就是这样翻车的），浏览器截图也拿不到像素。windows-for-muse 补上这一块：助手拿到真实截图，按 0-1000 归一化坐标点击，与显示缩放无关。

## 接口

| 接口 | 说明 |
|---|---|
| `GET /health` | 健康检查，返回屏幕尺寸 |
| `GET /shot` | 截图（JPEG，宽≤1280） |
| `POST /click` | 归一化坐标点击，支持左右中键、双击 |
| `POST /scroll` | 滚轮，amount 按格数（-20~20），可带坐标 |
| `POST /type` | 打字。Windows 下 SendInput+KEYEVENTF_UNICODE 注入，中文输入法截胡不了，中文/emoji 直接打，不碰剪贴板；控制字符拒绝 |
| `POST /key` | 按键/组合键，白名单+危险组合黑名单 |

所有请求带 `X-Token` 头；并发键鼠操作直接 409 不串台；单 IP 限流 120/分钟。

## 快速开始

```powershell
pip install flask pyautogui pillow
python agent.py
```

默认只绑 `127.0.0.1:8765`，启动打印随机 TOKEN（至少32字符），**启动后最小化窗口**，别让截图把 TOKEN 截进去。

远程使用（让云端助手连进来）只走私有网络：

```powershell
$env:PC_AGENT_HOST = "100.x.y.z"   # Tailscale 分配的地址，不要 0.0.0.0
python agent.py
```

并在 Tailscale ACL 里限制仅助手设备可访问 8765。用完 Ctrl+C 关掉。

## 实测踩过的坑

1. **中文输入法截胡打字**：拼音候选框会吃掉空格和数字。v2.2 起 /type 改 Unicode 注入解决，顺带支持中文。
2. **ToDesk 等远控服务拦截模拟键鼠**：`ToDesk_Service` 运行时所有模拟输入失效，用 windows-for-muse 前先停掉它。
3. **滚轮单位**：Windows 一个刻度是 WHEEL_DELTA=120，amount 要按格数换算。
4. **角点 FAILSAFE**：坐标夹紧避开屏幕四角，鼠标甩左上角可紧急中止。
5. **显示缩放**：坐标用 0-1000 归一化，200% 缩放也不偏。

## 安全（必读）

看图+任意点击+键盘输入 = **完整桌面控制权**。按键白名单只是防误操作护栏，不是安全隔离。真正的边界只有三条：

- 只绑本机或 Tailscale 私有 IP，**永远不要 0.0.0.0、不要公网映射、不要内网穿透到公网**
- TOKEN 不进聊天、不进 Git、不进截图；怀疑泄露重启换新
- 手动启停，用完关掉；电脑锁屏时它也操作不了

## 参与贡献

真实使用中踩到的坑最受欢迎，见 [CONTRIBUTING.md](CONTRIBUTING.md)。安全问题看 [SECURITY.md](SECURITY.md)。

觉得有用就点个 Star。

> 社区项目，非 Muse 官方项目。

## License

MIT
