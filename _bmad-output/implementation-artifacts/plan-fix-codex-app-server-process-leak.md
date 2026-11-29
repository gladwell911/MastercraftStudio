---
title: '修复 Windows Codex App Server 进程泄漏'
type: 'bugfix'
ticket: ''
created: '2026-11-29'
status: 'built'
baseline_revision: '7842b801ca5522b89cd03fa015da2aa2134c1aa4'
route: 'oneshot'
route_source: 'pinned'
review: 'none'
review_source: 'pinned'
lenses_ran: []
review_loop_iteration: 0
followup_review_recommended: false
context: ['D:/code/sj/mc/AGENTS.md']
warnings: []
deferred: []
---

<intent-contract>

## Intent

MC 每次后台刷新 Codex 历史都会为每个独立存储目录临时启动一个 stdio App Server。在 Windows npm 安装上，当前关闭只结束 `cmd.exe`，留下 `node.exe` 和 `codex.exe`。为每次 Windows stdio 启动建立独立 Job Object，先发 EOF，超时结束该 Job，确保每次刷新都能回收所属进程。

## Boundaries & Constraints

范围包含所有走基类 stdio 启动路径的调用者。保留原 CLI 解析、`CODEX_BIN`、启动参数、环境和历史刷新调度。共享 TUI 走独立 WebSocket，保留现有启动和关闭行为。改动和验证在源码或隔离候选包进行。日常安装、真实会话数据及已有遗留进程由用户另行处理。

## I/O & Edge-Case Matrix

| 场景 | 预期 |
|---|---|
| 服务端响应 EOF | 及时关闭 stdin，读完输出，Job 全部成员正常退出 |
| 子进程忽略 EOF或外壳先退出 | 到期仅结束本次 Job，确认成员归零。独立 Codex 继续运行 |
| 启动、归属、初始化失败 | 按失败阶段关闭管道和句柄，回收已创建进程，报告错误 |
| 重复关闭或重启 | 旧请求及时收到停止错误。旧读线程和停止操作只影响所属代次 |
| MC 或 CLI worker 异常退出 | Windows 关闭最后一个 Job 句柄后清除该代进程 |

</intent-contract>

## Code Map

- `codex_client.py:130,403,701,723,1033,1156,1176`。现有启动器解析、隐藏窗口参数、关闭与重启、管道与旧代次保护均在此。
- `codex_history.py:25,86,168,191`、`mc_frame_native_history.py:205,242,462`。复用多 home 历史读取及 `finally` 关闭，验证实际扫描入口。
- `codex_worker_process.py:587` 有停止后重试。`codex_native_terminal.py:95,335` 单独启动 WebSocket 服务，关闭时调用基类。
- `tests/test_codex_client_unit.py:1340` 已锁定旧等待者唤醒和旧 reader 隔离。`tests/test_codex_native_history.py` 有真实 Codex 与 wx 的隔离入口。

## Tasks & Acceptance

- [x] 先在 `tests/test_codex_app_server_process_windows.py` 添加 Windows 真实进程红测。临时 `.cmd` 转发到带最小 JSON-RPC 握手的夹具，夹具向测试报告后代 PID。通过 `CodexAppServerClient.close()` 关闭，旧代码须因已确认存在的后代仍存活而失败。使用进程句柄验活，夹具 `finally` 回收自己启动的进程。加入独立进程作误杀检查。
- [x] 在 `codex_windows_process.py` 实现 Windows stdio 启动和进程持有。用 Win32 `CreateProcessW` 挂起启动，先 `AssignProcessToJobObject`，再通过保留的主线程句柄 `ResumeThread`。Job 独占且不可继承，启用 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`。复用现有命令和窗口、环境语义，只继承三个标准流子端。失败时结束并等待仍挂起或已归属的实例，释放全部已取得的句柄。沿用源码和冻结 CPython，自带 Win32 接口即可接入。
- [x] 在 `codex_client.py` 接入 Windows stdio 生命周期。先撤销当前代并唤醒该代请求，再在总时限内关闭 stdin、持续排空旧输出，等待 Job 成员归零。stdin 写入停滞也受时限约束。超时时结束 Job 并限时确认回收，关闭管道和句柄。串行化同一客户端的发布、退休与替换，意外退出旧进程同样先回收后重启。读线程忽略已退休代次的消息。保留 WebSocket 与非 Windows 原路径。
- [x] 在 `tests/test_codex_app_server_process_windows.py` 覆盖 EOF、忽略 EOF、外壳先退出、初始化失败、重复关闭与重启、宿主异常退出。通过 `tests/test_codex_native_history.py` 的隔离夹具，用真实 npm shim 重复扫描，保留红绿证据。

验收条件

- 给定 Windows 的两个隔离 Codex home 和 MC 自建历史候选，当从真实扫描入口连续刷新至少 10 轮，每轮结束时该轮所属进程数为零，历史仍能更新，独立 Codex 保持运行。
- 给定挂起的 Windows stdio 服务端或先退出的启动器，当关闭超时时，只有该 Job 被结束，退出证据包含孙进程。
- 给定 onedir 隔离候选，当执行真实历史刷新和 worker 启停时，两者均无遗留。共享 TUI 测试仍能连接并保持原会话恢复语义。

## Implementation Notes

- 审查修补在同一个 `STARTUPINFOEX` 中设置 Job 列表和三个标准流句柄清单，保留挂起直到父端关闭子管道句柄，再恢复主线程。失败由同一 Job 回收。
- Windows reader 在传输 EOF 回调中无法创建或替换进程。外部调用重新连接时先回收旧进程树。
- `close()` 即使关停超时也尝试清理客户端自有的临时 home，并继续抛出原异常。持久 home 仍由调用者持有。
- 大帧回归用夹具只读首字节后暂停读入，使用握手标记证明已进入真实管道写入，随后验证关闭唤醒请求。

- Windows stdio 挂起创建启动器，仅向其传递三个标准流子端，再完成 Job 归属并恢复主线程。关闭先退休进程代次并唤醒请求，再由 stdin 写线程发 EOF。stdout/stderr 继续排空，超时仅终止本次 Job 并查证活跃成员归零。
- 真实红测在固定基线发现两个后代的进程句柄均未退出。源码通过 Windows 真实进程矩阵、两个隔离 home 的 10 轮 npm shim 扫描及共享 TUI。两个既有历史测试的 `409 tool_catalog_unavailable` 也在固定基线复现。
- 隔离候选 `mc.exe` 导入两个 home 的历史，扫描产生的 6 个进程句柄均退出。`mc_worker.exe` 就绪、读取真实隔离会话并以 0 退出，所属 3 个进程句柄均退出。

## Plan Change Log

- 当前 Windows UAC 已关闭，启动令牌为管理员，正式 `package_mc.ps1 -BuildOnly` 的非管理员门禁拒绝运行。隔离候选沿用同一 `zgwd.spec` 和 PyInstaller 参数构建并验收，发布包装脚本未执行。
- 此轮内置审查设为 `none`，独立 dog 按用户要求另行执行 `bmad-code-review`。

## Review Triage Log

## Design Notes

进程必须先纳入 Job 再执行。`Popen` 返回后绑定会与派生竞态，且 `Popen` 不保留主线程句柄以供恢复。`PROC_THREAD_ATTRIBUTE_JOB_LIST` 在 `CreateProcessW` 中原子完成 Job 绑定，避免宿主在挂起创建和显式归属之间死亡时留下孤儿。用 `QueryInformationJobObject` 确认活跃成员归零，超时显式结束该 Job 后再查询。仅凭进程名或旧 PID 无法安全归属既有孤儿。

## Verification

- `.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_codex_app_server_process_windows.py tests/test_codex_client_unit.py tests/test_codex_worker_process.py tests/test_codex_native_history.py tests/test_codex_native_terminal.py`。设置 `MC_TEST_CODEX_NATIVE` 指向兼容的原生 exe 以启用历史和 TUI 用例，新增扫描回归在扫描阶段将 `CODEX_BIN` 指向真实 npm shim。涉及 wx 的套件串行运行。
- `package_mc.ps1 -BuildOnly` 同时指定临时 `-DistPath` 和 `-WorkPath`，脚本会更新所指定的输出目录。验收用候选包的两个入口、临时 `USERPROFILE` 和 Codex home、隔离 OneDrive 夹具和候选历史目录，并设置 `MC_SHARED_TERMINAL_REGISTER=0`。
- `git diff --check`。

## Auto Run Result

- 状态 `built`。Windows stdio 每代以独立 Job 管理，先 EOF、排空和等待，再按超时回收整代进程。
- `codex_client.py` 接入 Job 生命周期、请求代次和读线程隔离。`codex_windows_process.py` 持有 Job、进程和标准流句柄。
- `tests/test_codex_app_server_process_windows.py` 覆盖真实 Windows 后代、独立进程、EOF、超时、外壳先退、初始化/分配失败、重启、阻塞 stdin、旧回调和宿主退出。`tests/test_codex_client_unit.py` 保留客户端合同。`tests/test_codex_native_history.py` 从实际历史扫描入口覆盖真实 npm shim。
- 完整串行复验 152 项通过，2 项旧历史场景的远程发送返回 `409 tool_catalog_unavailable`。固定基线同样报错。单独矩阵复验 10 项全部通过，含两个 home 的 10 轮扫描和历史更新。真实共享 TUI 通过。
- 隔离冻结候选验证了桌面历史导入和 worker 就绪、读取及关闭，观察到的 9 个 App Server 家族成员均退出。正式 BuildOnly 拒绝当前管理员令牌，候选以同一 spec 和参数直接构建。
- 内置审查 `none`，本次未启动内置审查镜头。独立审查在后续按用户指定流程开展。


### 审查修补结果

- 三项缺陷均先在 `7842b801ca5522b89cd03fa015da2aa2134c1aa4` 红测复现。修补后 6 项定向验证通过，包括 Windows 当场拒绝无效创建 Job 并关闭资源，以及大帧实际阻塞时唤醒请求。
- `codex_windows_process.py` 以创建属性原子绑定 Job。`codex_client.py` 限制 reader 发起替换，并保证清理自有 home 和传递关停异常。`tests/test_codex_app_server_process_windows.py` 补齐相应进程及故障注入回归。
- 串行源码回归 156 项通过，包括真实 npm shim 两 home 十轮扫描、worker 和真实共享 TUI。根据上轮固定基线，两个 `409 tool_catalog_unavailable` 的历史远程发送用例本轮未选。
- 同一 `zgwd.spec` 和 PyInstaller 参数重建隔离 onedir。`mc.exe` 再次导入两个 home 的历史并回收 6 个进程，`mc_worker.exe` 就绪、读取并关闭，所属 3 个进程全部退出。日常安装由原进程继续运行。
- 审查问题来自独立 dog 的 `bmad-code-review`。本轮内部审查 `none`。`git diff --check` 通过。
## 审查修补

原始修复基线为 `d82cc6b06bdf57e12fa6c8d0d5584296c460cfc1`。本轮使用 oneshot 直接执行既定修补，涉及同一客户端和 Windows 启动器。

- 在进程创建属性中同时指定 Job 和标准流句柄，消除创建到归属之间的窗口。用实际宿主在创建返回时被强杀验证，另覆盖创建属性失败和资源回收。
- 拒绝 reader 进入启动或替换分支。验证 stdout 已断且 launcher 尚存活时，同步回调的请求失败，外部调用能重建并回收旧 Job。
- 关停出错也要尝试删除该客户端拥有的临时 home，并将原异常交给调用者。验证持久 home 不受影响。
- 让夹具在大帧只读首字节后停止读取，再执行关闭，证明关停前有真实管道写入。
- 先红测，再复跑 Windows 进程矩阵、客户端、worker、真实两 home 十轮扫描和共享 TUI。基于新代码用同一 spec 构建并复验隔离 onedir 两入口。
