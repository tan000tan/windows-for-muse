# Changelog

## v2.2

- /type 改用 SendInput + KEYEVENTF_UNICODE：绕过中文输入法截胡，支持中文/emoji，不碰剪贴板。

## v2.1

- 按代码审查修复：scroll 格数换算、并发互斥 409、/type 控制字符拒绝、角点 FAILSAFE 夹紧、输入校验、TOKEN 至少32字符、单 IP 限流。
- 本机真机验证 16/16 通过（截图、坐标点击、滚动可用）。
