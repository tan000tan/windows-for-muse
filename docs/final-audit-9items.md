# windows-for-muse 9 项改善结尾独立终审报告

- **终审结论**：**附条件通过（可直接封版，无需再开微型修复窗口）**
- **审查范围**：`agent.py`、`security_p1a.py`、`test_m1.py`、`test_m2.py`、`requirements.txt`、`runtime_state.json`、`docs/verify-m3-report.md`、`docs/verify-m4-apps.md`、`docs/visual-grounding-eval.md`、服务目录与 `%TEMP%` 磁盘卫生。
- **审查原则**：绝对只读复审，未修改任何 `.py` 源码、测试或依赖，未执行任何 Git 写操作。

---

## A. 源码红线与测试独立复跑

### 1. 原始命令与复跑实测结果

```powershell
Push-Location "D:\software\windows-for-muse"
& ".\.venv\Scripts\python.exe" -m py_compile agent.py security_p1a.py test_m1.py test_m2.py
& ".\.venv\Scripts\python.exe" -m unittest test_m1 test_m2 -v
Pop-Location
```

- `py_compile` 退出码：`0`（4 个文件全部通过语法编译）。
- `unittest` 实测结果：**`Ran 18 tests in 0.734s` — `OK`**（`test_m1` 11 项 + `test_m2` 7 项全部通过）。

### 2. 源码安全与契约红线核查表

| 红线项目 | 源码核查证据 | 结论 |
|---|---|---|
| 仅绑 `127.0.0.1:8765`，拒绝 `0.0.0.0` | `agent.py` `validate_startup_config()`（L1349）强制校验 `BOUND_HOST == "127.0.0.1"` 与 `BOUND_PORT == 8765`，`test_m1` 回归验证通过 | `PASS` |
| 分路由限流豁免 `/health`，429 返 `retry_after_ms` | `agent.py` `RATE_LIMIT_EXEMPT_PATHS = {"/health"}`（L102）、`_classify_rate_limit()`（L1373）及 `guard()` 统一返回 `429` + `retry_after_ms` | `PASS` |
| 快捷键三档分级 | `agent.py` `HARD_BLOCKED_COMBOS`（L612）、`CONTROLLED_CONFIRM_COMBOS`（L620）、`_classify_and_validate_keys()`（L635）：`alt+f4` 强制 `confirm_required`、`win+r/l/x` 与 `ctrl+alt+del` 硬拦截、非法键 `400 bad_params` | `PASS` |
| `runtime_state.json` 零敏感内容 | `agent.py` `init_runtime_state()`（L230）与 `mark_clean_shutdown()`（L264）；实测文件仅含 `boot_id`、`started_at`、`pid`、`clean_shutdown`、`ended_at` | `PASS` |
| `scroll_epoch` 与 `409 stale_element_ref` | `agent.py` `UiaSnapshotStore.validate_ref()`（L1304）与 `_parse_element_ref()`（L3910）覆盖 `/scroll`、`/batch`、`/uia/invoke`、`/uia/set_value` | `PASS` |
| `transfer` 路径白名单与 `confirm_token` | `security_p1a.py` `TransferFileManager.validate_and_resolve()`（L271）与 `ConfirmStore.verify_and_consume_token()` 完整保留，未被 M1/M2 破坏 | `PASS` |

---

## B. 9 项改善逐项定级矩阵

| # | 改善项 | 终审定级 | 验证类型 | 证据路径与客观说明 |
|---|---|---|---|---|
| 1 | ToDesk 共存实测 | **`PARTIAL`** | 活进程真机实测 | [docs/verify-m3-report.md](file:///D:/software/windows-for-muse/docs/verify-m3-report.md)：已验证本地 `ToDesk_Service` 启停转换与本机运行态下 `click`/`type` 放行，但**未区分“仅服务运行”与“远控连接中”**，`409 clipboard_busy` 仅为伴随现象未单独复现，且 `invoke` 连续触发同区域单字符变更报 `422 noop_detected`。 |
| 2 | 微信 / Epic / SolidWorks 登录态实测 | **`PASS`** | 活进程纯只读真机实测 | [docs/verify-m4-apps.md](file:///D:/software/windows-for-muse/docs/verify-m4-apps.md)：三款应用均全程零写操作完成实测；报告如实注明了微信 `probe` 初次漏传 `hwnd` 返 `400` 及 `crop` 落聊天空白区（`stddev 1.7`）的边界，无夸大。 |
| 3 | 限流优化 | **`PASS`** | 单元测试 | `agent.py`（L102, L1373）+ `test_m1.py` 复跑通过（含常规/重负载桶隔离与 `/health` 豁免）。 |
| 4 | 快捷键白名单 | **`PASS`** | 单元测试（mock 按键） | `agent.py`（L612–L656）+ `test_m1.py` 复跑通过（三档分级与 `/batch` 同步覆盖）。 |
| 5 | 剪贴板恢复实测 | **`PASS`** | 活进程真机实测 | [docs/verify-m3-report.md](file:///D:/software/windows-for-muse/docs/verify-m3-report.md)：阶段 A（短/长文本 + 外部改写保护）与阶段 B（PNG + `CF_HDROP` 两阶段确认）及最终无损恢复均通过。 |
| 6 | 双屏 DPI（条件触发） | **`SKIPPED` + `PASS`** | 条件跳过 + 只读校准 | [docs/verify-m3-report.md](file:///D:/software/windows-for-muse/docs/verify-m3-report.md)：因仅 1 块显示器（`2560x1600 @ 1.25x`），双屏真机实测标 **`SKIPPED (skipped_single_display)`**；单屏校准（`0.0 px`）与多屏异 DPI 纯数学换算（`<= 0.003 px`）`PASS`。 |
| 7 | 视觉定位兜底评估 | **`PASS`** | 离线评估 | [docs/visual-grounding-eval.md](file:///D:/software/windows-for-muse/docs/visual-grounding-eval.md)：直接引用 M4 实测数据、明确硬件账本（16 GiB / RTX 5060 8GB）、显式标注「公开资料估算/未实测」并给出定级与 P3 重评触发条件。 |
| 8 | 重启自恢复告警 | **`PASS`** | 单元测试 + 活进程实测 | `agent.py`（L230–L284）+ `test_m1.py` 通过，且 M3 进程中断重拉时线上 `/health` 实测触发 `unclean_restart: true`。 |
| 9 | 虚拟列表锚点 | **`PASS`** | 单元测试 + 活进程顺带核对 | `agent.py`（L1304, L3910）+ `test_m2.py` 7 项复跑通过；M3 在 Edge [virtual_list.html](file:///D:/software/windows-for-muse/tests/fixtures/virtual_list.html) 顺带核对 `scroll_epoch: 1 -> 2` 与 `409 stale_element_ref` 通过。 |

---

## C. 磁盘卫生复查与遗留观察项处置建议

### 1. 磁盘卫生与依赖核查

| 检查项 | 实测结果 | 结论 |
|---|---|---|
| `transfer/` 目录残留 | `Get-ChildItem D:\software\windows-for-muse\transfer` 输出为空（`m3_clip_test.txt` 已清理） | `PASS` |
| 服务目录与 `%TEMP%` 截图残留 | 排除 `.venv` 与 `backup` 后无任何 `.png`/`.jpg`/`.jpeg`；`%TEMP%` 最近 2 小时无新增截图 | `PASS` |
| `requirements.txt` 与 `.venv` 一致性 | `.venv` `pip list --format=freeze` 与 `requirements.txt` 17 个锁定包完全一致（仅含 `pip==25.0.1`），无未批准重型依赖 | `PASS` |
| `backup/m2_pre/` 备份完好性 | 完整保留修改前 `agent.py`（`243746` 字节）与 `PROJECT_STATE.md`（`3370` 字节） | `PASS` |

### 2. 已暴露观察项处置建议

1. **`POST /clipboard` 定时恢复放弃覆盖时未写 `clipboard_overwritten` 日志** → **记入已知边界 / 延后**（防覆盖功能本身已在 M3 验证生效，`POST /paste` 已有显式 `409 clipboard_overwritten`，无需为此单独开窗）。
2. **ToDesk 运行态伴随 `409 clipboard_busy`（且“远控连接中”未测）** → **记入已知边界**（ToDesk 客户端剪贴板同步占用系统剪贴板属第三方应用行为；如后续有真实远控连接场景需求，再补测“远控连接中”对照）。
3. **`region_diff` 对单字符变化（`0.000229 < 0.005`）判 `422 noop_detected`** → **记入已知边界**（属默认 `0.005` 阈值在紧凑单字符变动场景下的预期灵敏度表现，调用方可通过缩小 `diff_region` 或显式传更小 `threshold` 规避）。
4. **微信 `probe` 初次漏传 `hwnd` 返 `400` 及中心 `crop` 落聊天空白区** → **已关闭 / 记入测试注意项**（[scripts/probe_m4_app.py](file:///D:/software/windows-for-muse/scripts/probe_m4_app.py) 已补传 `hwnd`，空白区属于微信界面布局特征）。

**封版建议**：以上 4 项均不涉及安全漏洞或核心契约破坏，**建议直接封版**，无需再开微型修复窗口。
